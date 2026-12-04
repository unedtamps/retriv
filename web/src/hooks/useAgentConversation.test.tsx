import { act, renderHook, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import * as apiModule from '../api'
import { clearChatHistory } from '../lib/chatHistoryStore'
import type { AgentChatEvent } from '../types'
import { useAgentConversation } from './useAgentConversation'

describe('useAgentConversation server-persisted sessions & resumable runs', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    clearChatHistory()
  })

  it('auto-resumes an in-flight server run on mount/refresh and streams to completion', async () => {
    vi.spyOn(apiModule.api, 'listAgentSessions').mockResolvedValue({
      items: [
        {
          id: 'sess-1',
          title: 'DDIA Comparison',
          summary: null,
          has_active_run: true,
          active_run: {
            id: 'run-1',
            session_id: 'sess-1',
            status: 'running',
            last_seq: 2,
            error_message: null,
            started_at: '2026-12-04T10:00:00Z',
            completed_at: null,
          },
          message_count: 1,
          created_at: '2026-12-04T10:00:00Z',
          updated_at: '2026-12-04T10:00:01Z',
          archived_at: null,
        },
      ],
      total: 1,
      offset: 0,
      limit: 50,
    })

    vi.spyOn(apiModule.api, 'getAgentSession').mockResolvedValue({
      id: 'sess-1',
      title: 'DDIA Comparison',
      summary: null,
      has_active_run: true,
      active_run: {
        id: 'run-1',
        session_id: 'sess-1',
        status: 'running',
        last_seq: 2,
        error_message: null,
        started_at: '2026-12-04T10:00:00Z',
        completed_at: null,
      },
      message_count: 1,
      created_at: '2026-12-04T10:00:00Z',
      updated_at: '2026-12-04T10:00:01Z',
      archived_at: null,
      referenced_docs: [],
      messages: [
        {
          id: 'msg-1',
          seq: 1,
          run_id: 'run-1',
          role: 'user',
          content: 'Compare simplicity in 2017 vs 2026.',
          sources: [],
          tool_calls: [],
          created_at: '2026-12-04T10:00:00Z',
        },
      ],
    })

    const streamSpy = vi
      .spyOn(apiModule, 'streamAgentRunEvents')
      .mockImplementation(async ({ onEvent }) => {
        const events: AgentChatEvent[] = [
          { type: 'turn_start', seq: 1, turns_allowed: 50 },
          {
            type: 'tool_call',
            seq: 2,
            name: 'search_context',
            arguments: { query: 'simplicity' },
          },
          {
            type: 'tool_result',
            seq: 3,
            name: 'search_context',
            preview: 'found passage',
            truncated: false,
          },
          {
            type: 'final',
            seq: 4,
            content: 'The 2026 edition expands simplicity [1].',
            sources: [
              {
                index: 1,
                document_id: 'doc-1',
                workspace_id: 'ws-1',
                filename: 'DDIA_2026.pdf',
                ordinal: 5,
              },
            ],
          },
        ]
        for (const ev of events) onEvent(ev)
      })

    const { result } = renderHook(() => useAgentConversation(vi.fn(), 'user-1'))

    await waitFor(() => {
      expect(streamSpy).toHaveBeenCalledWith(
        expect.objectContaining({ runId: 'run-1', afterSeq: 0 }),
      )
    })

    await waitFor(() => {
      expect(
        result.current.items.some(
          (item) =>
            item.kind === 'assistant' &&
            item.text === 'The 2026 edition expands simplicity [1].',
        ),
      ).toBe(true)
    })
    expect(result.current.busy).toBe(false)
  })

  it('creates a server session on send, cancels via server endpoint, and deletes on server', async () => {
    vi.spyOn(apiModule.api, 'listAgentSessions').mockResolvedValue({
      items: [],
      total: 0,
      offset: 0,
      limit: 50,
    })
    const createSpy = vi.spyOn(apiModule.api, 'createAgentSession').mockResolvedValue({
      id: 'sess-new',
      title: 'New conversation',
      summary: null,
      has_active_run: false,
      active_run: null,
      message_count: 0,
      created_at: '2026-12-04T10:00:00Z',
      updated_at: '2026-12-04T10:00:00Z',
      archived_at: null,
    })
    const startSpy = vi.spyOn(apiModule.api, 'startAgentMessage').mockResolvedValue({
      session_id: 'sess-new',
      user_message: {
        id: 'msg-u1',
        seq: 1,
        run_id: 'run-new',
        role: 'user',
        content: 'Summarize Q4',
        sources: [],
        tool_calls: [],
        created_at: '2026-12-04T10:00:01Z',
      },
      run: {
        id: 'run-new',
        session_id: 'sess-new',
        status: 'running',
        last_seq: 0,
        error_message: null,
        started_at: '2026-12-04T10:00:01Z',
        completed_at: null,
      },
    })
    const cancelSpy = vi.spyOn(apiModule.api, 'cancelAgentRun').mockResolvedValue({
      id: 'run-new',
      session_id: 'sess-new',
      status: 'cancelled',
      last_seq: 1,
      error_message: null,
      started_at: '2026-12-04T10:00:01Z',
      completed_at: '2026-12-04T10:00:02Z',
    })
    const deleteSpy = vi.spyOn(apiModule.api, 'deleteAgentSession').mockResolvedValue(undefined)

    // Hold the stream open until aborted
    vi.spyOn(apiModule, 'streamAgentRunEvents').mockImplementation(
      ({ signal }) =>
        new Promise<void>((_, reject) => {
          signal?.addEventListener('abort', () => {
            reject(new DOMException('Aborted', 'AbortError'))
          })
        }),
    )

    const { result } = renderHook(() => useAgentConversation(vi.fn(), 'user-1'))

    await waitFor(() => {
      expect(apiModule.api.listAgentSessions).toHaveBeenCalled()
    })

    act(() => {
      result.current.setDraft('Summarize Q4')
    })

    act(() => {
      void result.current.send()
    })

    await waitFor(() => {
      expect(createSpy).toHaveBeenCalled()
      expect(startSpy).toHaveBeenCalledWith('sess-new', 'Summarize Q4')
    })

    act(() => {
      result.current.stop()
    })
    expect(cancelSpy).toHaveBeenCalledWith('run-new')

    act(() => {
      result.current.deleteSession('sess-new')
    })
    expect(deleteSpy).toHaveBeenCalledWith('sess-new')
  })
})
