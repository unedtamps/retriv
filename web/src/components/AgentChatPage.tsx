import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { CirclePlus, PanelLeft, Square } from 'lucide-react'
import type { AgentConversation, ChatItem, ToolStep } from '../hooks/useAgentConversation'
import type { ProcessingRuns } from '../hooks/useProcessingRuns'
import type { AgentChatSource, AgentVisualSpec, ProcessingRun, Workspace } from '../types'
import { useIsDesktop } from '../hooks/useIsDesktop'
import { ChatAnswerCard, type CitationTarget } from './ChatAnswerCard'
import { ChatHistoryDrawer } from './ChatHistoryDrawer'
import { ChatSidebar } from './ChatSidebar'
import { ChatProcessingBanner } from './ChatProcessingBanner'

const SIDEBAR_KEY = 'retriv.chat.sidebar'
/** Distance from the bottom that still counts as "following the stream". */
const FOLLOW_THRESHOLD_PX = 48

const SUGGESTIONS_SINGLE = [
  'What is in this workspace?',
  'Summarize the most recent report',
  'Which rows have the highest amounts?',
]

const SUGGESTIONS_MULTI = [
  'What documents are indexed across my workspaces?',
  'Summarize the most recent report with citations',
  'Compare key figures across uploaded tables',
]

interface TurnGroup {
  key: number
  question: string | null
  calls: ToolStep[]
  texts: string[]
  sources: AgentChatSource[]
  visuals: AgentVisualSpec[]
  streaming: boolean
  errors: string[]
}

function groupTurns(items: ChatItem[]): TurnGroup[] {
  const turns: TurnGroup[] = []
  let current: TurnGroup | null = null

  const start = (question: string | null): TurnGroup => {
    const turn: TurnGroup = {
      key: turns.length,
      question,
      calls: [],
      texts: [],
      sources: [],
      visuals: [],
      streaming: false,
      errors: [],
    }
    turns.push(turn)
    current = turn
    return turn
  }

  for (const item of items) {
    if (item.kind === 'user') {
      start(item.text)
      continue
    }
    const turn: TurnGroup = current ?? start(null)
    if (item.kind === 'activity') {
      turn.calls.push(...item.calls)
      continue
    }
    if (item.kind === 'visual') {
      const exists =
        item.visual.id !== undefined &&
        turn.visuals.some((existing) => existing.id === item.visual.id)
      if (!exists) turn.visuals.push(item.visual)
      continue
    }
    if (item.kind === 'assistant') {
      turn.texts.push(item.text)
      if (item.sources !== undefined) turn.sources = item.sources
      if (item.visuals !== undefined) turn.visuals = item.visuals
      turn.streaming = item.streaming === true
      continue
    }
    if (item.kind === 'error') {
      turn.errors.push(item.text)
    }
  }
  return turns
}

export function AgentChatPage({
  conversation,
  runs,
  workspace,
  workspaceCount = 1,
  onOpenSource,
}: {
  conversation: AgentConversation
  runs: ProcessingRuns
  workspace: Workspace
  workspaceCount?: number
  onOpenSource?: (target: CitationTarget) => void
}) {
  const { items, draft, setDraft, busy, send, stop, newConversation } = conversation
  const isDesktop = useIsDesktop()
  const [sidebarOpen, setSidebarOpen] = useState(() => {
    if (typeof localStorage === 'undefined') return true
    return localStorage.getItem(SIDEBAR_KEY) !== 'collapsed'
  })
  const [historyOpen, setHistoryOpen] = useState(false)
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const inputRef = useRef<HTMLTextAreaElement | null>(null)
  const followRef = useRef(true)
  const turns = useMemo(() => groupTurns(items), [items])
  const empty = items.length === 0
  const multiWorkspace = workspaceCount > 1
  const suggestions = multiWorkspace ? SUGGESTIONS_MULTI : SUGGESTIONS_SINGLE
  const closeHistory = useCallback(() => setHistoryOpen(false), [])
  const activeRun: ProcessingRun | null = multiWorkspace
    ? (runs.runs[0] ?? null)
    : (runs.runs.find((run) => run.workspace_id === workspace.id) ?? null)

  const scrollToBottom = useCallback(() => {
    const scroller = scrollRef.current
    if (scroller !== null) scroller.scrollTop = scroller.scrollHeight
  }, [])

  const handleScroll = useCallback(() => {
    const scroller = scrollRef.current
    if (scroller === null) return
    const distance =
      scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight
    followRef.current = distance <= FOLLOW_THRESHOLD_PX
  }, [])

  useEffect(() => {
    // Streaming updates only follow the bottom while the user is already
    // there. Scrolling up hands control back to the reader.
    if (followRef.current) scrollToBottom()
  }, [items, busy, scrollToBottom])

  useEffect(() => {
    localStorage.setItem(SIDEBAR_KEY, sidebarOpen ? 'open' : 'collapsed')
  }, [sidebarOpen])

  // The chat is its own viewport: the page around it stays put and only the
  // transcript, sidebar list and composer scroll area move.
  useEffect(() => {
    document.body.classList.add('chat-viewport')
    return () => document.body.classList.remove('chat-viewport')
  }, [])

  useEffect(() => {
    const el = inputRef.current
    if (el === null) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`
  }, [draft])

  const sendMessage = () => {
    if (busy || draft.trim() === '') return
    followRef.current = true
    void send()
  }

  const composer = (
    <form
      className="chat-composer"
      onSubmit={(event) => {
        event.preventDefault()
        sendMessage()
      }}
    >
      <textarea
        ref={inputRef}
        className="chat-input"
        rows={1}
        autoFocus
        placeholder={multiWorkspace ? 'Ask across all workspaces…' : 'Ask this workspace…'}
        value={draft}
        maxLength={8000}
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
            event.preventDefault()
            sendMessage()
          }
        }}
      />
      {busy ? (
        <button type="button" className="chat-stop" onClick={stop}>
          <Square aria-hidden="true" size={12} />
          Stop
        </button>
      ) : (
        <button
          type="submit"
          className="chat-send"
          disabled={draft.trim() === ''}
        >
          Send
        </button>
      )}
    </form>
  )

  return (
    <div className="chat-room">
      <h1 className="sr-only">Chat</h1>

      {isDesktop ? (
        <ChatSidebar
          conversation={conversation}
          collapsed={!sidebarOpen}
          onToggle={() => setSidebarOpen((open) => !open)}
        />
      ) : null}

      <div className="chat-main">
        {isDesktop ? null : (
          <div className="chat-topbar">
            <button
              type="button"
              className="chat-history-tab"
              aria-controls="chat-history-drawer"
              aria-expanded={historyOpen}
              onClick={() => setHistoryOpen(true)}
            >
              <PanelLeft aria-hidden="true" size={13} />
              History
            </button>

            <button
              type="button"
              className="chat-new-task"
              aria-label="New task"
              onClick={() => {
                followRef.current = true
                newConversation()
                setHistoryOpen(false)
              }}
            >
              <CirclePlus aria-hidden="true" size={13} />
              New task
            </button>
          </div>
        )}

        <div
          ref={scrollRef}
          data-testid="chat-transcript"
          className="chat-scroll"
          onScroll={handleScroll}
        >
          <div className="chat-column">
            {activeRun === null ? null : <ChatProcessingBanner run={activeRun} />}

            {empty ? (
              <div className="chat-empty">
                <div className="inline-flex items-center gap-2 rounded-control border border-line bg-surface px-2.5 py-1 font-mono text-[0.7rem] text-ink-muted">
                  <span
                    className={`h-1.5 w-1.5 rounded-full ${
                      activeRun !== null ? 'bg-warn' : 'bg-accent'
                    }`}
                    aria-hidden="true"
                  />
                  <span>
                    {workspaceCount > 1
                      ? `All workspaces (${workspaceCount})`
                      : workspace.name}
                  </span>
                  {activeRun !== null ? (
                    <span className="text-warn">· Indexing active</span>
                  ) : (
                    <span className="text-ink-faint">· Ready</span>
                  )}
                </div>
                <h2 className="chat-empty-title">
                  {multiWorkspace ? 'Ask across your workspaces' : 'Ask this workspace'}
                </h2>
                <p className="chat-empty-copy">
                  Search documents, query tabular sheets, and verify every claim with direct
                  page-level citations.
                </p>
                <div className="chat-suggestions">
                  {suggestions.map((suggestion) => (
                    <button
                      key={suggestion}
                      type="button"
                      className="chat-suggestion"
                      onClick={() => {
                        setDraft(suggestion)
                        inputRef.current?.focus()
                      }}
                    >
                      {suggestion}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              turns.map((turn) => {
                const isLiveTurn = busy && turn.key === turns.length - 1
                const showAnswer =
                  turn.texts.length > 0 ||
                  turn.calls.length > 0 ||
                  turn.visuals.length > 0 ||
                  turn.errors.length > 0 ||
                  isLiveTurn
                return (
                  <div className="chat-turn" key={turn.key}>
                    {turn.question === null ? null : (
                      <div className="chat-user-row">
                        <p className="chat-user-bubble">{turn.question}</p>
                      </div>
                    )}
                    {showAnswer ? (
                      <ChatAnswerCard
                        calls={turn.calls}
                        texts={turn.texts}
                        sources={turn.sources}
                        visuals={turn.visuals}
                        streaming={turn.streaming}
                        busy={isLiveTurn}
                        errors={turn.errors}
                        multiWorkspace={multiWorkspace}
                        onOpenSource={onOpenSource}
                      />
                    ) : null}
                  </div>
                )
              })
            )}
          </div>
        </div>

        <div className="chat-composer-area">
          <div className="chat-composer-wrap">{composer}</div>
        </div>
      </div>

      {isDesktop ? null : (
        <ChatHistoryDrawer
          open={historyOpen}
          onClose={closeHistory}
          conversation={conversation}
        />
      )}
    </div>
  )
}
