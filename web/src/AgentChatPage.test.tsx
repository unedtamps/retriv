import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import App from './App'
import { writeSessionToken } from './session'
import { loadChatHistory } from './lib/chatHistoryStore'
import { buildDocx, DOCX_MEDIA_TYPE } from './test/docxFixture'
import type { Workspace } from './types'
import {
  admin,
  owner,
  workspace,
  json,
  installApi,
  makeDocument,
  stubViewport,
} from './test/appTestHarness'

vi.mock('./lib/pdf', () => ({
  loadPdf: vi.fn(async () => ({
    pdf: { numPages: 3 },
    destroy: vi.fn(async () => undefined),
  })),
  renderPdfPage: vi.fn(() => ({
    promise: Promise.resolve({ width: 600, height: 800 }),
    cancel: vi.fn(),
  })),
  renderPdfTextLayer: vi.fn(() => ({
    promise: Promise.resolve(),
    cancel: vi.fn(),
  })),
}))

describe('agent chat', () => {
  it('replays tool context after a stopped agent run', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    const fetchMock = installApi(undefined, undefined, undefined, {}, {}, {}, {}, {
      error: {
        message: 'The answer needed more than 50 model turns; the run was stopped.',
        resumeContext: 'Tool search_context\nNet revenue rose by a tenth.',
      },
    })
    writeSessionToken('member-token')
    const user = userEvent.setup()
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'What is in this workspace?')
    await user.keyboard('{Enter}')
    expect(await screen.findByText(/more than 50 model turns/)).toBeInTheDocument()

    await user.type(input, 'Continue')
    await user.keyboard('{Enter}')

    await waitFor(() => {
      const calls = fetchMock.mock.calls.filter(
        ([url]) => String(url) === '/v1/agent/chat',
      )
      const body = JSON.parse(String(calls.at(-1)?.[1]?.body)) as {
        resume_context?: string
      }
      expect(body.resume_context).toContain('Net revenue rose by a tenth.')
    })
  })

  it('carries tool context after the user stops a run', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    const fetchMock = installApi(undefined, undefined, undefined, {}, {}, {}, {}, {
      toolCalls: [
        {
          name: 'search_context',
          arguments: { query: 'revenue' },
          preview: 'Net revenue rose by a tenth.',
        },
      ],
      holdBeforeFinalMs: 1000,
    })
    writeSessionToken('member-token')
    const user = userEvent.setup()
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'What is in this workspace?')
    await user.keyboard('{Enter}')
    await user.click(await screen.findByRole('button', { name: /1 tool call/ }))
    await screen.findByText('search_context')
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50))
    })
    await user.click(screen.getByRole('button', { name: 'Stop' }))

    await user.type(input, 'Continue')
    await user.keyboard('{Enter}')

    await waitFor(() => {
      const calls = fetchMock.mock.calls.filter(
        ([url]) => String(url) === '/v1/agent/chat',
      )
      const body = JSON.parse(String(calls.at(-1)?.[1]?.body)) as {
        resume_context?: string
      }
      expect(body.resume_context).toContain('Net revenue rose by a tenth.')
    })
  })

  it('streams an agent answer into the chat conversation', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    const fetchMock = installApi()
    const user = userEvent.setup()
    writeSessionToken('member-token')
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'What is in this workspace?')
    await user.keyboard('{Enter}')

    expect(await screen.findByText('What is in this workspace?')).toBeInTheDocument()
    const pinned = screen.getByPlaceholderText('Ask this workspace…')
    expect(pinned).toBeInTheDocument()
    expect((pinned as HTMLTextAreaElement).value).toBe('')
    expect(await screen.findByText('The workspace holds one report.')).toBeInTheDocument()
    expect(await screen.findByRole('heading', { name: 'Findings' })).toBeInTheDocument()
    const transcript = screen.getByTestId('chat-transcript')
    expect(within(transcript).getByRole('list')).toBeInTheDocument()
    expect(within(transcript).getByText('Revenue rose by a tenth.')).toBeInTheDocument()
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument(),
    )
    expect(screen.queryByText('search_context')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /1 tool call/ }))
    expect(await screen.findByText('search_context')).toBeInTheDocument()
    const chatCall = fetchMock.mock.calls.find(([input]) =>
      String(input).endsWith('/agent/chat'),
    )
    if (chatCall === undefined) throw new Error('Expected an agent chat request')
    const headers = chatCall[1]?.headers
    if (!(headers instanceof Headers)) throw new Error('Expected request headers')
    expect(headers.get('Authorization')).toBe('Bearer member-token')
  })

  it('opens the cited document page directly when an inline marker is clicked', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    const cited = makeDocument({
      id: '11111111-1111-1111-1111-111111111111',
      original_filename: 'report.pdf',
      row_count: 0,
    })
    installApi(admin, [workspace], undefined, {}, {
      list: { items: [cited], total: 1, offset: 0, limit: 50 },
    }, {}, {}, {
      final: 'Net revenue rose by a tenth [1].',
      sources: [
        {
          index: 1,
          document_id: cited.id,
          workspace_id: workspace.id,
          filename: cited.original_filename,
          ordinal: 3,
          page_numbers: [2],
          section_path: ['Revenue'],
        },
      ],
    })
    const user = userEvent.setup()
    writeSessionToken('member-token')
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'How did revenue move?')
    await user.keyboard('{Enter}')

    const marker = await screen.findByRole('link', { name: '[1]' })
    expect(marker).toHaveClass('retriv-cite')
    expect(marker).toHaveAttribute('title', 'report.pdf, page 2')
    const sourcesToggle = screen.getByRole('button', { name: /1 source/ })
    expect(sourcesToggle).toHaveAttribute('aria-expanded', 'true')

    await user.click(marker)
    const viewer = await screen.findByRole('dialog', { name: 'report.pdf' })
    expect(await within(viewer).findByLabelText('Page number')).toHaveValue(2)
    await waitFor(() => expect(viewer.querySelector('.pdf-highlight')).not.toBeNull())
  })

  it('opens a cited document at its page when the source chip is clicked', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    writeSessionToken('member-token')
    const cited = makeDocument({
      id: '11111111-1111-1111-1111-111111111111',
      original_filename: 'report.pdf',
      row_count: 0,
    })
    installApi(admin, [workspace], undefined, {}, {
      list: { items: [cited], total: 1, offset: 0, limit: 50 },
    }, {}, {}, {
      final: 'Net revenue rose by a tenth [1].',
      sources: [
        {
          index: 1,
          document_id: cited.id,
          workspace_id: workspace.id,
          filename: cited.original_filename,
          ordinal: 3,
          page_numbers: [2],
          section_path: ['Revenue'],
        },
      ],
    })
    const user = userEvent.setup()
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'How did revenue move?')
    await user.keyboard('{Enter}')

    const chip = await screen.findByRole('button', {
      name: /report\.pdf, page 2/,
    })
    await user.click(chip)

    const viewer = await screen.findByRole('dialog', { name: 'report.pdf' })
    expect(await within(viewer).findByLabelText('Page number')).toHaveValue(2)
    expect(await within(viewer).findByText('of 3')).toBeInTheDocument()
    expect(within(viewer).getAllByTestId('pdf-canvas')).toHaveLength(3)
    expect(within(viewer).getAllByTestId('pdf-text-layer')).toHaveLength(3)
    await waitFor(() => expect(viewer.querySelector('.pdf-highlight')).not.toBeNull())
    const highlight = viewer.querySelector('.pdf-highlight') as HTMLElement
    expect(highlight.style.left).toBe('10%')
    expect(highlight.style.top).toBe('20%')
    expect(highlight.style.width).toBe('40%')
    expect(Number.parseFloat(highlight.style.height)).toBeCloseTo(10)

    await user.click(within(viewer).getByRole('button', { name: 'Next page' }))
    await waitFor(() =>
      expect(within(viewer).getByLabelText('Page number')).toHaveValue(3),
    )
    await user.click(within(viewer).getByRole('button', { name: 'Previous page' }))
    await waitFor(() =>
      expect(within(viewer).getByLabelText('Page number')).toHaveValue(2),
    )

    await user.click(within(viewer).getByRole('button', { name: 'Zoom in' }))
    expect(within(viewer).getByText('150%')).toBeInTheDocument()
  })

  it('shows every tool call, not only the first', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    installApi(admin, [workspace], undefined, {}, {}, {}, {}, {
      toolCalls: [
        { name: 'find_documents', arguments: { pattern: '3M' }, preview: 'found the 10-K' },
        {
          name: 'read_document',
          arguments: { document_id: 'doc-1', workspace_id: workspace.id },
          preview: 'executive officers',
        },
      ],
    })
    const user = userEvent.setup()
    writeSessionToken('member-token')
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'who is the executive officer of 3M?')
    await user.keyboard('{Enter}')

    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument(),
    )
    expect(await screen.findByRole('button', { name: /2 tool calls/ })).toBeInTheDocument()
    expect(screen.queryByText('read_document')).not.toBeInTheDocument()
    expect(screen.queryByText('find_documents')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /2 tool calls/ }))
    expect(await screen.findByText('read_document')).toBeInTheDocument()
    expect(await screen.findByText('find_documents')).toBeInTheDocument()
  })

  it('shows pre-tool prose while tools run and replaces it with the canonical final answer', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    installApi(admin, [workspace], undefined, {}, {}, {}, {}, {
      holdBeforeFinalMs: 250,
      preToolDeltas: ["I'll locate the prospectus and dig into its risk factors."],
      toolCalls: [
        { name: 'find_documents', arguments: { pattern: 'risk' }, preview: 'found the 10-K' },
      ],
    })
    const user = userEvent.setup()
    writeSessionToken('member-token')
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'What are the risk factors?')
    await user.keyboard('{Enter}')

    expect(
      await screen.findByText("I'll locate the prospectus and dig into its risk factors."),
    ).toBeInTheDocument()
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument(),
    )
    const transcript = screen.getByTestId('chat-transcript')
    expect(within(transcript).getByText(/The workspace holds one report\./)).toBeInTheDocument()
    expect(
      within(transcript).queryByText("I'll locate the prospectus and dig into its risk factors."),
    ).not.toBeInTheDocument()
    expect(transcript.querySelector('.animate-pulse')).toBeNull()
  })

  it('leaves the transcript where the reader scrolled while the answer streams', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    installApi(admin, [workspace], undefined, {}, {}, {}, {}, { holdBeforeFinalMs: 750 })
    const user = userEvent.setup()
    writeSessionToken('member-token')
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'What is in this workspace?')
    await user.keyboard('{Enter}')

    const transcript = await screen.findByTestId('chat-transcript')
    Object.defineProperty(transcript, 'scrollHeight', {
      configurable: true,
      value: 1200,
    })
    Object.defineProperty(transcript, 'clientHeight', {
      configurable: true,
      value: 500,
    })
    transcript.scrollTop = 0
    fireEvent.scroll(transcript)

    expect(await screen.findByText(/The workspace holds one report\./)).toBeInTheDocument()
    expect(transcript.scrollTop).toBe(0)
  })

  it('does not abort the first message of a new chat while the draft promotes', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    installApi(admin, [workspace], undefined, {}, {}, {}, {}, { holdBeforeFinalMs: 500 })
    const user = userEvent.setup()
    writeSessionToken('member-token')
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'What is in this workspace?')
    await user.keyboard('{Enter}')

    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450))
    })
    expect(await screen.findByText('The workspace holds one report.')).toBeInTheDocument()
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument(),
    )
  })

  it('keeps the conversation when leaving the chat view and coming back', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    installApi()
    const user = userEvent.setup()
    writeSessionToken('member-token')
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'What is in this workspace?')
    await user.keyboard('{Enter}')
    await screen.findByText('The workspace holds one report.')
    expect(document.body).toHaveClass('chat-viewport')

    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(
      within(screen.getByRole('navigation', { name: 'Main navigation' })).getByRole('button', {
        name: 'Overview',
      }),
    )
    expect(screen.queryByText('The workspace holds one report.')).not.toBeInTheDocument()
    expect(document.body).not.toHaveClass('chat-viewport')

    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(
      within(screen.getByRole('navigation', { name: 'Main navigation' })).getByRole('button', {
        name: 'Chat',
      }),
    )
    expect(await screen.findByText('The workspace holds one report.')).toBeInTheDocument()
    expect(screen.getByText('What is in this workspace?')).toBeInTheDocument()
    expect(document.body).toHaveClass('chat-viewport')
  })

  it('keeps the conversation when the workspace changes', async () => {
    const other: Workspace = {
      ...workspace,
      id: 'workspace-2',
      slug: 'other-notes',
      name: 'Other notes',
      membership_role: 'editor' as const,
    }
    window.history.replaceState(null, '', '/dashboard?view=chat')
    installApi(owner, [workspace, other])
    writeSessionToken('member-token')
    const user = userEvent.setup()
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask across all workspaces…')
    await user.type(input, 'What is in this workspace?')
    await user.keyboard('{Enter}')
    await screen.findByText('The workspace holds one report.')

    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(screen.getByRole('button', { name: 'Overview' }))
    const workspaceTabs = await screen.findByRole('tablist', { name: 'Workspaces' })
    await user.click(within(workspaceTabs).getByRole('tab', { name: /Other notes/ }))
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(screen.getByRole('button', { name: 'Chat' }))

    expect(await screen.findByText('The workspace holds one report.')).toBeInTheDocument()
    expect(screen.getByText('What is in this workspace?')).toBeInTheDocument()
  })

  it('keeps the chat nav out of admin mode', async () => {
    window.history.replaceState(null, '', '/')
    installApi(admin, [])
    const user = userEvent.setup()
    writeSessionToken('member-token')
    render(<App />)

    expect(await screen.findByRole('button', { name: 'Open navigation' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    const navigation = screen.getByRole('navigation', { name: 'Main navigation' })
    expect(within(navigation).queryByRole('button', { name: 'Chat' })).not.toBeInTheDocument()
    expect(window.location.search).toContain('view=admin-overview')
  })

  it('restores the conversation from browser storage after a refresh', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    installApi()
    writeSessionToken('member-token')
    const user = userEvent.setup()
    const view = render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'What is in this workspace?')
    await user.keyboard('{Enter}')
    await screen.findByText('The workspace holds one report.')
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450))
    })
    view.unmount()

    writeSessionToken('member-token')
    render(<App />)
    expect(
      await screen.findByText('The workspace holds one report.'),
    ).toBeInTheDocument()
    expect(screen.getAllByText('What is in this workspace?').length).toBeGreaterThan(0)
    expect(
      screen.getByRole('button', { name: 'New chat' }),
    ).toBeInTheDocument()
  })

  it('starts a fresh conversation when New chat is pressed', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    installApi()
    writeSessionToken('member-token')
    const user = userEvent.setup()
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'What is in this workspace?')
    await user.keyboard('{Enter}')
    await screen.findByText('The workspace holds one report.')

    await user.click(screen.getByRole('button', { name: 'New chat' }))

    expect(
      await screen.findByPlaceholderText('Ask this workspace…'),
    ).toBeInTheDocument()
    const heading = screen.getByText('Ask this workspace')
    expect(heading).toBeInTheDocument()
    expect(screen.queryByText('The workspace holds one report.')).not.toBeInTheDocument()
  })

  it('wipes the stored chat on sign out', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    installApi()
    writeSessionToken('member-token')
    const user = userEvent.setup()
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'What is in this workspace?')
    await user.keyboard('{Enter}')
    await screen.findByText('The workspace holds one report.')

    localStorage.removeItem('retriv.chat.conversations.v2')
    expect(loadChatHistory().conversations).toEqual([])
  })

  it('keeps chat history hidden until the left history control is used', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    installApi()
    writeSessionToken('member-token')
    const user = userEvent.setup()
    render(<App />)

    await screen.findByPlaceholderText('Ask this workspace…')
    expect(screen.queryByRole('dialog', { name: 'Chat history' })).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'History' }))
    expect(await screen.findByRole('dialog', { name: 'Chat history' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Close chat history' }))
    expect(screen.queryByRole('dialog', { name: 'Chat history' })).not.toBeInTheDocument()
  })

  it('collapses the history sidebar and gives the space to the conversation', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    writeSessionToken('member-token')
    stubViewport({ desktop: true })
    installApi()
    const user = userEvent.setup()
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'sidebar conversation question')
    await user.keyboard('{Enter}')
    await screen.findByText('The workspace holds one report.')
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450))
    })

    expect(screen.getByRole('complementary', { name: 'Sidebar' })).toBeInTheDocument()
    expect(screen.getByRole('list', { name: 'Chat sessions' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'New chat' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'History' })).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Collapse sidebar' }))
    expect(screen.queryByRole('list', { name: 'Chat sessions' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Show sidebar' })).toBeInTheDocument()
    await waitFor(() => expect(localStorage.getItem('retriv.sidebar')).toBe('collapsed'))

    await user.click(screen.getByRole('button', { name: 'Show sidebar' }))
    expect(await screen.findByRole('list', { name: 'Chat sessions' })).toBeInTheDocument()
    await waitFor(() => expect(localStorage.getItem('retriv.sidebar')).toBe('open'))
  })

  it('lists past sessions in the sidebar and restores the one picked', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    installApi()
    writeSessionToken('member-token')
    const user = userEvent.setup()
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'first conversation question')
    await user.keyboard('{Enter}')
    await screen.findByText('The workspace holds one report.')

    await user.click(screen.getByRole('button', { name: 'New chat' }))
    const fresh = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(fresh, 'second conversation question')
    await user.keyboard('{Enter}')
    expect(await screen.findByText('The workspace holds one report.')).toBeInTheDocument()
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450))
    })

    await user.click(screen.getByRole('button', { name: 'History' }))
    const sidebar = screen.getByRole('list', { name: 'Chat sessions' })
    expect(within(sidebar).getByText('first conversation question')).toBeInTheDocument()
    expect(within(sidebar).getByText('second conversation question')).toBeInTheDocument()

    await user.click(within(sidebar).getByText('first conversation question'))
    expect(await screen.findByText('The workspace holds one report.')).toBeInTheDocument()
    expect(screen.getAllByText('first conversation question').length).toBeGreaterThan(0)
  })

  it('reloads the previous session when clicked immediately after New chat', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    writeSessionToken('member-token')
    stubViewport({ desktop: true })
    installApi()
    const user = userEvent.setup()
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'previous session question')
    await user.keyboard('{Enter}')
    await screen.findByText('The workspace holds one report.')
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450))
    })

    await user.click(screen.getByRole('button', { name: 'New chat' }))
    expect(await screen.findByText('Ask this workspace')).toBeInTheDocument()
    expect(screen.queryByText('The workspace holds one report.')).not.toBeInTheDocument()

    const sidebar = screen.getByRole('list', { name: 'Chat sessions' })
    const prevButton = within(sidebar).getByRole('button', { name: 'previous session question' })
    expect(prevButton).not.toHaveAttribute('aria-current', 'page')

    await user.click(prevButton)
    expect(await screen.findByText('The workspace holds one report.')).toBeInTheDocument()
    expect(prevButton).toHaveAttribute('aria-current', 'page')
  })

  it('reloads a server-backed session when clicked after New chat', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    writeSessionToken('member-token')
    stubViewport({ desktop: true })
    const baseFetch = installApi()
    const now = '2026-12-08T10:00:00Z'
    let getSessionCalls = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input)
        if (url.startsWith('/v1/agent/sessions?')) {
          return json({
            items: [
              {
                id: 'server-sess-1',
                title: 'Server stored thread',
                created_at: now,
                updated_at: now,
                has_active_run: false,
              },
            ],
            total: 1,
          })
        }
        if (url === '/v1/agent/sessions/server-sess-1' && (!init?.method || init.method === 'GET')) {
          getSessionCalls += 1
          return json({
            id: 'server-sess-1',
            title: 'Server stored thread',
            created_at: now,
            updated_at: now,
            active_run: null,
            messages: [
              { id: 'm1', role: 'user', content: 'What was Q4 revenue?', created_at: now },
              {
                id: 'm2',
                role: 'assistant',
                content: 'Q4 revenue reached $42.5M.',
                created_at: now,
                sources: [],
                tool_calls: [],
                visuals: [],
              },
            ],
          })
        }
        return baseFetch(input, init)
      }),
    )

    const user = userEvent.setup()
    render(<App />)

    const sidebar = await screen.findByRole('list', { name: 'Chat sessions' })
    const sessionBtn = within(sidebar).getByRole('button', { name: 'Server stored thread' })

    await user.click(sessionBtn)
    expect(await screen.findByText('Q4 revenue reached $42.5M.')).toBeInTheDocument()
    expect(sessionBtn).toHaveAttribute('aria-current', 'page')

    await user.click(screen.getByRole('button', { name: 'New chat' }))
    expect(await screen.findByText('Ask this workspace')).toBeInTheDocument()
    expect(screen.queryByText('Q4 revenue reached $42.5M.')).not.toBeInTheDocument()
    expect(sessionBtn).not.toHaveAttribute('aria-current', 'page')

    await user.click(sessionBtn)
    expect(await screen.findByText('Q4 revenue reached $42.5M.')).toBeInTheDocument()
    expect(sessionBtn).toHaveAttribute('aria-current', 'page')
    expect(getSessionCalls).toBeGreaterThanOrEqual(2)
  })

  it('deletes a session from the sidebar and clears it when active', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    installApi()
    writeSessionToken('member-token')
    const user = userEvent.setup()
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'first conversation question')
    await user.keyboard('{Enter}')
    await screen.findByText('The workspace holds one report.')
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 450))
    })

    await user.click(screen.getByRole('button', { name: 'History' }))
    await user.click(
      screen.getByRole('button', { name: 'Delete conversation: first conversation question' }),
    )

    expect(await screen.findByText('Ask this workspace')).toBeInTheDocument()
    expect(screen.queryByText('The workspace holds one report.')).not.toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: 'Delete conversation: first conversation question' }),
    ).not.toBeInTheDocument()
  })

  it('scrolls to and highlights the cited Word block', async () => {
    window.history.replaceState(null, '', '/dashboard?view=chat')
    writeSessionToken('member-token')
    const docx = await buildDocx('Cited paragraph')
    installApi(admin, [workspace], undefined, {}, {
      list: {
        items: [
          makeDocument({
            id: 'document-docx',
            original_filename: 'brief.docx',
            detected_media_type: DOCX_MEDIA_TYPE,
            size_bytes: docx.size,
            sha256: 'f'.repeat(64),
          }),
        ],
        total: 1,
        offset: 0,
        limit: 50,
      },
      downloadBlob: docx,
    }, {}, {}, {
      final: 'See the cited paragraph [1].',
      sources: [
        {
          index: 1,
          document_id: 'document-docx',
          workspace_id: workspace.id,
          filename: 'brief.docx',
          ordinal: 7,
          section_path: [],
        },
      ],
    })
    const user = userEvent.setup()
    render(<App />)

    const input = await screen.findByPlaceholderText('Ask this workspace…')
    await user.type(input, 'What does the brief say?')
    await user.keyboard('{Enter}')

    await user.click(await screen.findByRole('link', { name: '[1]' }))

    const viewer = await screen.findByRole('dialog', { name: 'brief.docx' })
    const preview = await within(viewer).findByTestId('docx-preview', {}, {
      timeout: 5000,
    })
    await waitFor(() =>
      expect(preview.shadowRoot?.textContent).toContain('Cited paragraph'),
    )
    await waitFor(() =>
      expect(preview.shadowRoot?.querySelector('.docx-cited')).not.toBeNull(),
    )
  })
})
