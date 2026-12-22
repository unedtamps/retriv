import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  api,
  getErrorMessage,
  isUnauthorized,
  streamAgentChat,
  streamAgentRunEvents,
} from '../api'
import {
  loadChatHistory,
  saveChatHistory,
  titleOf,
  type StoredChatHistory,
  type StoredConversation,
} from '../lib/chatHistoryStore'
import type {
  AgentChatEvent,
  AgentChatHistoryMessage,
  AgentChatSource,
  AgentSessionMessage,
  AgentVisualSpec,
} from '../types'

export interface ToolStep {
  name: string
  arguments: Record<string, unknown>
  preview: string
  truncated: boolean
  startedAt?: number
  durationMs?: number
}

export type ChatItem =
  | { kind: 'user'; text: string }
  | {
      kind: 'assistant'
      text: string
      streaming?: boolean
      sources?: AgentChatSource[]
      visuals?: AgentVisualSpec[]
    }
  | { kind: 'visual'; visual: AgentVisualSpec }
  | { kind: 'activity'; id?: string; calls: ToolStep[] }
  | { kind: 'error'; text: string }

export const HISTORY_LIMIT = 20

export function historyOf(items: ChatItem[]): AgentChatHistoryMessage[] {
  return items
    .filter((item): item is Extract<ChatItem, { kind: 'user' | 'assistant' }> =>
      item.kind === 'user' || item.kind === 'assistant')
    .slice(-HISTORY_LIMIT)
    .map((item) => ({ role: item.kind, content: item.text }))
}

function messagesToChatItems(messages: AgentSessionMessage[]): ChatItem[] {
  const result: ChatItem[] = []
  for (const msg of messages) {
    if (msg.role === 'user') {
      result.push({ kind: 'user', text: msg.content })
      continue
    }
    if (msg.role === 'assistant') {
      if (msg.tool_calls && msg.tool_calls.length > 0) {
        result.push({
          kind: 'activity',
          id: `msg-act-${msg.id}`,
          calls: msg.tool_calls.map((call) => ({
            name: call.name,
            arguments: call.arguments,
            preview: call.preview ?? '',
            truncated: call.truncated ?? false,
          })),
        })
      }
      result.push({
        kind: 'assistant',
        text: msg.content,
        sources: msg.sources && msg.sources.length > 0 ? msg.sources : undefined,
        visuals: msg.visuals && msg.visuals.length > 0 ? msg.visuals : undefined,
      })
      continue
    }
    if (msg.role === 'error') {
      result.push({ kind: 'error', text: msg.content })
    }
  }
  return result
}

const RESUME_CONTEXT_CHARS = 12_000
const RESUME_TOOL_RESULT_CHARS = 1_200

function toolContextOf(items: ChatItem[]): string | undefined {
  const calls = items
    .filter((item): item is Extract<ChatItem, { kind: 'activity' }> => item.kind === 'activity')
    .flatMap((item) => item.calls)
    .filter((call) => call.preview !== '')
  if (calls.length === 0) return undefined
  return calls
    .slice(-8)
    .map(
      (call) =>
        `Tool ${call.name} ${JSON.stringify(call.arguments)}\n${call.preview.slice(0, RESUME_TOOL_RESULT_CHARS)}`,
    )
    .join('\n\n')
    .slice(0, RESUME_CONTEXT_CHARS)
}

export function useAgentConversation(onUnauthorized: () => void, ownerId?: string) {
  const [history, setHistory] = useState<StoredChatHistory>(() => loadChatHistory(ownerId))
  const active = useMemo(
    () => history.conversations.find((entry) => entry.id === history.activeId) ?? null,
    [history],
  )
  const [items, setItems] = useState<ChatItem[]>([])
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [serverReady, setServerReady] = useState(false)
  const abortRef = useRef<AbortController | null>(null)
  const sessionIdRef = useRef<string>(crypto.randomUUID())
  const serverModeRef = useRef(false)
  const serverSessionIdsRef = useRef<Set<string>>(new Set())
  const activeRunIdRef = useRef<string | null>(null)
  const streamingRef = useRef(false)
  const epochRef = useRef(0)
  const busyRef = useRef(busy)
  busyRef.current = busy
  const itemsRef = useRef(items)
  itemsRef.current = items
  const onUnauthorizedRef = useRef(onUnauthorized)
  onUnauthorizedRef.current = onUnauthorized

  // Marks every streaming assistant item as settled so partial answers stop
  // showing the blinking cursor even when a run errors out or disconnects.
  const settleStreaming = useCallback(() => {
    setItems((current) =>
      current.map((item) =>
        item.kind === 'assistant' && item.streaming === true
          ? { kind: 'assistant', text: item.text }
          : item,
      ),
    )
  }, [])

  useEffect(() => {
    setHistory((current) =>
      current.ownerId === ownerId ? current : loadChatHistory(ownerId),
    )
  }, [ownerId])

  const buildEventHandler = useCallback(
    (activityId: string) => {
      const appendDelta = (chunk: string) => {
        if (streamingRef.current) {
          setItems((current) => {
            const last = current[current.length - 1]
            if (last === undefined || last.kind !== 'assistant') {
              return [...current, { kind: 'assistant', text: chunk, streaming: true }]
            }
            return [
              ...current.slice(0, -1),
              { kind: 'assistant', text: last.text + chunk, streaming: true },
            ]
          })
          return
        }
        streamingRef.current = true
        setItems((current) => [
          ...current,
          { kind: 'assistant', text: chunk, streaming: true },
        ])
      }

      const patchActivity = (patch: (calls: ToolStep[]) => ToolStep[]) => {
        setItems((current) =>
          current.map((item) =>
            item.kind === 'activity' && item.id === activityId
              ? { kind: 'activity', id: activityId, calls: patch(item.calls) }
              : item,
          ),
        )
      }

      const onEvent = (event: AgentChatEvent) => {
        if (event.type === 'turn_start') {
          streamingRef.current = false
          settleStreaming()
          return
        }
        if (event.type === 'message_delta') {
          if (event.content) appendDelta(event.content)
          return
        }
        if (event.type === 'tool_call') {
          streamingRef.current = false
          settleStreaming()
          patchActivity((calls) => [
            ...calls,
            {
              name: event.name ?? 'tool',
              arguments: event.arguments ?? {},
              preview: '',
              truncated: false,
              startedAt: performance.now(),
            },
          ])
          return
        }
        if (event.type === 'tool_result') {
          patchActivity((calls) =>
            calls.map((call, index) =>
              index === calls.length - 1
                ? {
                    ...call,
                    preview: event.preview ?? '',
                    truncated: event.truncated ?? false,
                    durationMs:
                      call.startedAt === undefined
                        ? undefined
                        : performance.now() - call.startedAt,
                    startedAt: undefined,
                  }
                : call,
            ),
          )
          return
        }
        if (event.type === 'visual') {
          if (event.visual !== undefined) {
            setItems((current) => [...current, { kind: 'visual', visual: event.visual! }])
          }
          return
        }
        if (event.type === 'message' || event.type === 'final') {
          streamingRef.current = false
          const sources = event.type === 'final' ? event.sources : undefined
          const visuals = event.type === 'final' ? event.visuals : undefined
          setItems((current) => {
            if (event.type === 'final') {
              let lastUserIdx = -1
              for (let i = current.length - 1; i >= 0; i -= 1) {
                if (current[i].kind === 'user') {
                  lastUserIdx = i
                  break
                }
              }
              let lastStreamingText = ''
              const cleaned = current.filter((item, index) => {
                if (index <= lastUserIdx || item.kind !== 'assistant') return true
                if (item.streaming === true) lastStreamingText = item.text
                return false
              })
              return [
                ...cleaned,
                { kind: 'assistant', text: event.content ?? lastStreamingText, sources, visuals },
              ]
            }
            const last = current[current.length - 1]
            if (last !== undefined && last.kind === 'assistant' && last.streaming === true) {
              return [
                ...current.slice(0, -1),
                { kind: 'assistant', text: event.content ?? last.text, sources, visuals },
              ]
            }
            return [...current, { kind: 'assistant', text: event.content ?? '', sources, visuals }]
          })
          if (event.type === 'final') {
            setHistory((current) => ({
              ...current,
              conversations: current.conversations.map((entry) =>
                entry.id === sessionIdRef.current
                  ? { ...entry, resumeContext: undefined }
                  : entry,
              ),
            }))
          }
          return
        }
        if (event.type === 'cancelled') {
          streamingRef.current = false
          settleStreaming()
          return
        }
        if (event.type === 'error') {
          streamingRef.current = false
          settleStreaming()
          setItems((current) => [
            ...current,
            { kind: 'error', text: event.message ?? 'The agent run failed.' },
          ])
          if (event.resume_context) {
            setHistory((current) => {
              const id = sessionIdRef.current
              const existing = current.conversations.find((entry) => entry.id === id)
              return {
                ...current,
                activeId: id,
                conversations: existing
                  ? current.conversations.map((entry) =>
                      entry.id === id
                        ? { ...entry, resumeContext: event.resume_context }
                        : entry,
                    )
                  : [
                      {
                        id,
                        title: titleOf(itemsRef.current),
                        items: itemsRef.current,
                        updatedAt: new Date().toISOString(),
                        resumeContext: event.resume_context,
                      },
                      ...current.conversations,
                    ],
              }
            })
          }
        }
      }

      return { onEvent, settleStreaming }
    },
    [settleStreaming],
  )

  const attachToRun = useCallback(
    async (runId: string, afterSeq: number, activityId: string) => {
      const runEpoch = epochRef.current
      const controller = new AbortController()
      abortRef.current = controller
      activeRunIdRef.current = runId
      busyRef.current = true
      setBusy(true)
      const { onEvent, settleStreaming } = buildEventHandler(activityId)
      try {
        await streamAgentRunEvents({
          runId,
          afterSeq,
          signal: controller.signal,
          onEvent: (event) => {
            if (epochRef.current !== runEpoch) return
            onEvent(event)
          },
        })
      } catch (caught) {
        if (epochRef.current !== runEpoch) return
        streamingRef.current = false
        settleStreaming()
        if (isUnauthorized(caught)) {
          onUnauthorized()
        } else if ((caught as Error).name !== 'AbortError') {
          const detail = getErrorMessage(caught)
          setItems((current) => [...current, { kind: 'error', text: detail }])
        }
      } finally {
        const ownsRun = abortRef.current === controller
        if (ownsRun) abortRef.current = null
        if (activeRunIdRef.current === runId) activeRunIdRef.current = null
        if (epochRef.current === runEpoch && ownsRun) {
          streamingRef.current = false
          settleStreaming()
          setBusy(false)
        }
      }
    },
    [buildEventHandler, onUnauthorized],
  )

  const hydrateServerSession = useCallback(
    async (sessionId: string, signal?: AbortSignal) => {
      try {
        const detail = await api.getAgentSession(sessionId, signal)
        if (sessionIdRef.current !== sessionId) return
        const loadedItems = messagesToChatItems(detail.messages)
        if (detail.active_run && detail.active_run.status === 'running') {
          const activityId = crypto.randomUUID()
          setItems([...loadedItems, { kind: 'activity', id: activityId, calls: [] }])
          void attachToRun(detail.active_run.id, 0, activityId)
        } else {
          setItems(loadedItems)
        }
        setHistory((current) => ({
          ...current,
          conversations: current.conversations.map((entry) =>
            entry.id === sessionId
              ? {
                  ...entry,
                  title: detail.title,
                  items: loadedItems,
                  updatedAt: detail.updated_at,
                }
              : entry,
          ),
        }))
      } catch (caught) {
        if ((caught as Error).name === 'AbortError') return
        if (isUnauthorized(caught)) onUnauthorized()
      }
    },
    [attachToRun, onUnauthorized],
  )

  useEffect(() => {
    const controller = new AbortController()
    api
      .listAgentSessions({ limit: 50, signal: controller.signal })
      .then((result) => {
        serverModeRef.current = true
        for (const item of result.items) serverSessionIdsRef.current.add(item.id)
        setHistory((current) => {
          const byId = new Map(current.conversations.map((c) => [c.id, c]))
          const merged: StoredConversation[] = result.items.map((item) => {
            const local = byId.get(item.id)
            return {
              id: item.id,
              title: item.title,
              items: local?.items ?? [],
              updatedAt: item.updated_at,
              resumeContext: local?.resumeContext,
            }
          })
          const activeExists =
            current.activeId !== null && merged.some((entry) => entry.id === current.activeId)
          const nextActiveId = activeExists
            ? current.activeId
            : (result.items.find((item) => item.has_active_run)?.id ?? null)
          return {
            ...current,
            activeId: nextActiveId,
            conversations: merged,
          }
        })
        setServerReady(true)
      })
      .catch((caught: unknown) => {
        if ((caught as Error).name === 'AbortError') return
        if (isUnauthorized(caught)) onUnauthorizedRef.current()
      })
    return () => controller.abort()
  }, [ownerId])

  const commitTranscript = (promote: boolean) => {
    const transcript = itemsRef.current
    if (transcript.length === 0) return
    const id = sessionIdRef.current
    setHistory((current) => {
      const existing = current.conversations.find((entry) => entry.id === id)
      const updated: StoredConversation = {
        id,
        title: existing?.title && existing.title !== 'New conversation'
          ? existing.title
          : titleOf(transcript),
        items: transcript,
        updatedAt: existing?.updatedAt ?? new Date().toISOString(),
        resumeContext: existing?.resumeContext,
      }
      const conversations = existing
        ? current.conversations.map((entry) => (entry.id === id ? updated : entry))
        : [updated, ...current.conversations]
      return promote || current.activeId === id
        ? { ...current, activeId: id, conversations }
        : { ...current, conversations }
    })
  }

  const loadDraft = () => {
    sessionIdRef.current = crypto.randomUUID()
    activeRunIdRef.current = null
    streamingRef.current = false
    busyRef.current = false
    itemsRef.current = []
    setItems([])
    setBusy(false)
  }

  const rememberToolContext = () => {
    const snapshot = itemsRef.current
    const context = toolContextOf(snapshot)
    if (context === undefined) return
    const id = sessionIdRef.current
    setHistory((current) => {
      const existing = current.conversations.find((entry) => entry.id === id)
      return {
        ...current,
        conversations: existing
          ? current.conversations.map((entry) =>
              entry.id === id ? { ...entry, resumeContext: context } : entry,
            )
          : [
              {
                id,
                title: titleOf(snapshot),
                items: snapshot,
                updatedAt: new Date().toISOString(),
                resumeContext: context,
              },
              ...current.conversations,
            ],
      }
    })
  }

  useEffect(() => {
    if (history.activeId !== null && history.activeId === sessionIdRef.current) {
      return
    }
    abortRef.current?.abort()
    activeRunIdRef.current = null
    epochRef.current += 1
    streamingRef.current = false
    busyRef.current = false
    setBusy(false)
    if (active === null) {
      loadDraft()
      return
    }
    sessionIdRef.current = active.id
    setItems(active.items)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [history.activeId])

  useEffect(() => {
    if (!serverReady || history.activeId === null) return
    if (!serverSessionIdsRef.current.has(history.activeId)) return
    if (busyRef.current) return
    const controller = new AbortController()
    void hydrateServerSession(history.activeId, controller.signal)
    return () => controller.abort()
  }, [history.activeId, serverReady, hydrateServerSession])

  useEffect(() => {
    const timer = setTimeout(() => commitTranscript(true), 300)
    return () => clearTimeout(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [items])

  useEffect(() => {
    saveChatHistory(history)
  }, [history])

  useEffect(() => () => abortRef.current?.abort(), [])

  const send = async () => {
    const message = draft.trim()
    if (message === '' || busy) return
    setDraft('')
    busyRef.current = true
    setBusy(true)
    const withQuestion: ChatItem[] = [...items, { kind: 'user', text: message }]
    const activityId = crypto.randomUUID()
    const activity: ChatItem = { kind: 'activity', id: activityId, calls: [] }
    setItems([...withQuestion, activity])

    if (serverModeRef.current) {
      const sendEpoch = epochRef.current
      try {
        let targetSessionId = sessionIdRef.current
        if (!serverSessionIdsRef.current.has(targetSessionId)) {
          const created = await api.createAgentSession()
          if (epochRef.current !== sendEpoch) return
          targetSessionId = created.id
          sessionIdRef.current = created.id
          serverSessionIdsRef.current.add(created.id)
          const now = created.updated_at
          setHistory((current) => ({
            ...current,
            activeId: created.id,
            conversations: [
              {
                id: created.id,
                title: titleOf(withQuestion),
                items: withQuestion,
                updatedAt: now,
              },
              ...current.conversations.filter((entry) => entry.id !== created.id),
            ],
          }))
        } else {
          setHistory((current) => ({
            ...current,
            conversations: current.conversations.map((entry) =>
              entry.id === targetSessionId
                ? { ...entry, updatedAt: new Date().toISOString() }
                : entry,
            ),
          }))
        }

        const started = await api.startAgentMessage(targetSessionId, message)
        if (epochRef.current !== sendEpoch) return
        await attachToRun(started.run.id, 0, activityId)
        return
      } catch (caught) {
        if (epochRef.current !== sendEpoch) return
        streamingRef.current = false
        settleStreaming()
        if (isUnauthorized(caught)) {
          onUnauthorized()
        } else if ((caught as Error).name !== 'AbortError') {
          const detail = getErrorMessage(caught)
          setItems((current) => [...current, { kind: 'error', text: detail }])
        }
        setBusy(false)
        return
      }
    }

    setHistory((current) => ({
      ...current,
      conversations: current.conversations.map((entry) =>
        entry.id === sessionIdRef.current
          ? { ...entry, updatedAt: new Date().toISOString() }
          : entry,
      ),
    }))
    const controller = new AbortController()
    abortRef.current = controller
    const { onEvent } = buildEventHandler(activityId)

    try {
      const resumeContext = history.conversations.find(
        (entry) => entry.id === sessionIdRef.current,
      )?.resumeContext
      await streamAgentChat({
        message,
        history: historyOf(items),
        sessionId: sessionIdRef.current,
        resumeContext,
        signal: controller.signal,
        onEvent,
      })
    } catch (caught) {
      streamingRef.current = false
      settleStreaming()
      if (isUnauthorized(caught)) {
        onUnauthorized()
      } else if ((caught as Error).name !== 'AbortError') {
        const detail = getErrorMessage(caught)
        setItems((current) => [...current, { kind: 'error', text: detail }])
      }
    } finally {
      const ownsRun = abortRef.current === controller
      if (ownsRun) abortRef.current = null
      if (ownsRun) {
        streamingRef.current = false
        settleStreaming()
        setBusy(false)
      }
    }
  }

  const stop = () => {
    rememberToolContext()
    const runId = activeRunIdRef.current
    if (serverModeRef.current && runId !== null) {
      activeRunIdRef.current = null
      void api.cancelAgentRun(runId).catch((caught: unknown) => {
        if (isUnauthorized(caught)) onUnauthorized()
      })
    }
    abortRef.current?.abort()
  }

  const newConversation = () => {
    rememberToolContext()
    abortRef.current?.abort()
    commitTranscript(false)
    setHistory((current) => (current.activeId === null ? current : { ...current, activeId: null }))
    epochRef.current += 1
    loadDraft()
    setDraft('')
  }

  const selectSession = (id: string) => {
    if (id === history.activeId && id === sessionIdRef.current) return
    rememberToolContext()
    commitTranscript(false)
    epochRef.current += 1
    setHistory((current) => ({ ...current, activeId: id }))
  }

  const deleteSession = (id: string) => {
    abortRef.current?.abort()
    commitTranscript(false)
    const wasActive = history.activeId === id
    epochRef.current += 1
    if (serverModeRef.current && serverSessionIdsRef.current.has(id)) {
      serverSessionIdsRef.current.delete(id)
      void api.deleteAgentSession(id).catch((caught: unknown) => {
        if (isUnauthorized(caught)) onUnauthorized()
      })
    }
    setHistory((current) => ({
      ...current,
      activeId: current.activeId === id ? null : current.activeId,
      conversations: current.conversations.filter((entry) => entry.id !== id),
    }))
    if (wasActive) loadDraft()
  }

  return {
    items,
    draft,
    setDraft,
    busy,
    send,
    stop,
    newConversation,
    sessions: history.conversations,
    activeId: history.activeId,
    selectSession,
    deleteSession,
  }
}

export type AgentConversation = ReturnType<typeof useAgentConversation>
