import { screen, within } from '@testing-library/react'
import type userEvent from '@testing-library/user-event'
import { expect, vi } from 'vitest'
import type { ProcessingActivityStreamEvent } from '../api'
import type {
  AgentChatSource,
  CurrentUser,
  DocumentGraph,
  DocumentGraphNode,
  DocumentUpload,
  Workspace,
} from '../types'

export const admin: CurrentUser = {
  id: 'user-admin',
  username: 'admin',
  role: 'admin',
  is_active: true,
}

export const owner: CurrentUser = {
  id: 'user-owner',
  username: 'maya',
  role: 'user',
  is_active: true,
}

export const workspace: Workspace = {
  id: 'workspace-1',
  slug: 'launch-notes',
  name: 'Launch notes',
  description: 'Product planning and release research.',
  created_at: '2026-09-23T08:00:00Z',
  membership_role: 'owner' as const,
  member_count: 3,
  can_upload: true,
  can_download: true,
  can_search_context: true,
  can_manage_members: true,
  can_delete: true,
}

export async function gotoOverview(
  user: ReturnType<typeof userEvent.setup>,
  heading = 'Launch notes',
) {
  await screen.findByRole('button', { name: 'Open navigation' })
  await user.click(screen.getByRole('button', { name: 'Open navigation' }))
  await user.click(
    within(screen.getByRole('navigation', { name: 'Main navigation' })).getByRole('button', {
      name: 'Overview',
    }),
  )
  const close = screen.queryByRole('button', { name: 'Close navigation drawer' })
  if (close !== null) await user.click(close)
  return screen.findByRole('heading', { name: heading, level: 1 })
}

export function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

export function installApi(
  user: CurrentUser = admin,
  workspaces: Workspace[] = [workspace],
  uploadResponse?: Response,
  processingResponses: { runs?: unknown } = {},
  documents: {
    list?: unknown
    graph?: DocumentGraph
    deleted?: string[]
    search?: unknown
    download?: 'ok' | 'forbidden'
    downloadBlob?: Blob
  } = {},
  members: { list?: unknown } = {},
  auth: { refresh?: 'ok' | 'rejected'; meFirst?: 'ok' | 'expired' } = {},
  chat: {
    holdBeforeFinalMs?: number
    preToolDeltas?: string[]
    toolCalls?: { name: string; arguments: Record<string, unknown>; preview: string }[]
    final?: string
    sources?: AgentChatSource[]
    error?: { message: string; resumeContext?: string }
  } = {},
) {
  const refreshes: string[] = []
  const logouts: string[] = []
  const processingStreams: ReadableStreamDefaultController<Uint8Array>[] = []
  const pushProcessingActivity = (event: ProcessingActivityStreamEvent) => {
    const encoder = new TextEncoder()
    for (const controller of processingStreams) {
      try {
        controller.enqueue(encoder.encode(`data: ${JSON.stringify(event)}\n\n`))
      } catch {
        // The server side of that stream is already closed.
      }
    }
  }
  let meCalls = 0
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    if (url === '/v1/setup/status') {
      return json({ needs_admin: false, setup_allowed: true })
    }
    if (url === '/v1/auth/token') {
      expect(init?.body).toBeInstanceOf(URLSearchParams)
      return json({
        access_token: 'signed-token',
        token_type: 'bearer',
        expires_in: 3600,
        refresh_token: `rt_${'a'.repeat(43)}`,
        refresh_expires_in: 2592000,
      })
    }
    if (url === '/v1/auth/refresh') {
      if (auth.refresh === 'rejected') {
        return json({ code: 'invalid_credentials' }, 401)
      }
      refreshes.push(String(init?.body))
      return json({
        access_token: 'refreshed-token',
        token_type: 'bearer',
        expires_in: 3600,
        refresh_token: `rt_${'b'.repeat(43)}`,
        refresh_expires_in: 2592000,
      })
    }
    if (url === '/v1/auth/logout') {
      logouts.push(String(init?.body))
      return new Response(null, { status: 204 })
    }
    if (url === '/v1/auth/me') {
      meCalls += 1
      if (auth.meFirst === 'expired' && meCalls === 1) {
        return json({ code: 'invalid_credentials' }, 401)
      }
      return json(user)
    }
    if (url.startsWith('/v1/workspaces?')) {
      return json({ items: workspaces, total: workspaces.length, offset: 0, limit: 100 })
    }
    if (url.endsWith('/agent/chat')) {
      const encoder = new TextEncoder()
      const stream = new ReadableStream<Uint8Array>({
        async start(controller) {
          init?.signal?.addEventListener('abort', () => {
            try {
              controller.error(new DOMException('The request was aborted.', 'AbortError'))
            } catch {
            }
          })
          const toolCalls = chat.toolCalls ?? [
            { name: 'search_context', arguments: { query: 'anything' }, preview: 'top hit' },
          ]
          const early = [
            { type: 'turn_start', turns_allowed: 50 },
            ...(chat.preToolDeltas ?? []).map((content) => ({
              type: 'message_delta' as const,
              content,
            })),
            ...toolCalls.flatMap((call) => [
              { type: 'tool_call', name: call.name, arguments: call.arguments },
              {
                type: 'tool_result',
                name: call.name,
                length: call.preview.length,
                truncated: false,
                preview: call.preview,
              },
            ]),
          ]
          for (const frame of early) {
            controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`))
          }
          if (chat.error !== undefined) {
            controller.enqueue(
              encoder.encode(
                `data: ${JSON.stringify({
                  type: 'error',
                  message: chat.error.message,
                  retryable: false,
                  resume_context: chat.error.resumeContext,
                })}\n\n`,
              ),
            )
            controller.close()
            return
          }
          if (chat.holdBeforeFinalMs !== undefined) {
            await new Promise((resolve) => setTimeout(resolve, chat.holdBeforeFinalMs))
          }
          if (init?.signal?.aborted) return
          const final = {
            type: 'final',
            content:
              chat.final ??
              'The workspace holds one report.\n\n## Findings\n\n- Revenue rose by a tenth.',
            sources: chat.sources,
          }
          controller.enqueue(encoder.encode(`data: ${JSON.stringify(final)}\n\n`))
          controller.close()
        },
      })
      return new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream' },
      })
    }
    if (url === '/v1/api-keys') {
      return json({ items: [], total: 0, offset: 0, limit: 50 })
    }
    if (url.startsWith('/v1/admin/workspaces?') || url === '/v1/admin/workspaces') {
      if (init?.method === 'POST') throw new Error(`Unexpected request: ${url}`)
      return json({
        items: workspaces.map((workspace) => ({
          ...workspace,
          members: [
            {
              user_id: 'member-1',
              username: 'workspace-owner',
              role: 'owner' as const,
              granted_by_user_id: user.id,
              created_at: '2026-09-23T08:00:00Z',
              updated_at: '2026-09-23T08:00:00Z',
            },
          ],
        })),
        total: workspaces.length,
        offset: 0,
        limit: 100,
      })
    }
    const adminMemberPut = url.match(/^\/v1\/admin\/workspaces\/[^/]+\/members\/([^/]+)$/)
    if (adminMemberPut !== null && init?.method === 'PUT') {
      return json({
        user_id: adminMemberPut[1],
        username: 'workspace-owner',
        role: 'viewer',
        granted_by_user_id: user.id,
        created_at: '2026-09-23T08:00:00Z',
        updated_at: '2026-09-23T08:00:00Z',
      })
    }
    const documentList = url.match(/^\/v1\/workspaces\/[^/]+\/documents(\?|$)/)
    if (documentList !== null && (init?.method === undefined || init.method === 'GET')) {
      return json(documents.list ?? { items: [], total: 0, offset: 0, limit: 50 })
    }
    const documentGraph = url.match(/^\/v1\/workspaces\/([^/]+)\/documents\/graph(\?|$)/)
    if (documentGraph !== null && (init?.method === undefined || init.method === 'GET')) {
      if (documents.graph !== undefined) return json(documents.graph)
      const list = documents.list as { items?: DocumentUpload[] } | undefined
      const items = list?.items ?? []
      const nodes = items.map((item) => {
        const node = {
          document_id: item.id,
          filename: item.original_filename,
          title: item.profile?.title ?? null,
          doc_category: item.profile?.doc_category ?? null,
          doc_subtype: item.profile?.doc_subtype ?? null,
          period_label: item.profile?.period_label ?? null,
          effective_date: item.profile?.effective_date ?? null,
          status: item.status,
          primary_entity: item.profile?.primary_entities?.[0]?.name ?? null,
          version_group_id: item.version?.group_id ?? null,
          version_group_name: item.version?.group_name ?? null,
          version_relation_kind: item.version?.relation_kind ?? null,
          version_rank: item.version?.version_rank ?? null,
          version_count: item.version?.version_count ?? null,
          is_latest: item.version?.is_latest ?? null,
          is_superseded: item.version?.is_superseded ?? false,
        }
        return node as DocumentGraphNode
      })
      return json({
        workspace_id: documentGraph[1],
        nodes,
        edges: [],
      } satisfies DocumentGraph)
    }
    const versionSuggestions = url.match(
      /^\/v1\/workspaces\/[^/]+\/documents\/version-suggestions(\?|$)/,
    )
    if (versionSuggestions !== null && (init?.method === undefined || init.method === 'GET')) {
      return json({ items: [], total: 0 })
    }
    const downloadMatch = url.match(/^\/v1\/workspaces\/[^/]+\/documents\/([^/?]+)\/download/)
    if (downloadMatch !== null) {
      if (documents.download === 'forbidden') return json({ code: 'insufficient_workspace_permission' }, 403)
      const body = documents.downloadBlob
        ?? new Blob(['%PDF-1.7 fake'], { type: 'application/pdf' })
      // jsdom's Response stringifies a Blob body instead of reading it, so the
      // bytes have to go in as an ArrayBuffer.
      return new Response(await body.arrayBuffer(), {
        status: 200,
        headers: { 'Content-Type': body.type || 'application/pdf' },
      })
    }
    const chunkRegions = url.match(
      /^\/v1\/workspaces\/[^/]+\/documents\/[^/]+\/chunks\/\d+\/regions$/,
    )
    if (chunkRegions !== null && (init?.method === undefined || init.method === 'GET')) {
      return json({
        regions: [
          {
            page_no: 2,
            bbox: [0.1, 0.2, 0.5, 0.3],
            kind: 'text',
            ref: '',
            anchor: '',
          },
          {
            page_no: null,
            bbox: null,
            kind: 'docx-block',
            ref: '',
            anchor: 'docx-0',
          },
        ],
      })
    }
    const documentGet = url.match(/^\/v1\/workspaces\/[^/]+\/documents\/([^/?]+)$/)
    if (documentGet !== null && (init?.method === undefined || init.method === 'GET')) {
      const list = documents.list as { items: Array<Record<string, unknown>> } | undefined
      const existing = list?.items.find((item) => item.id === documentGet[1])
      if (existing !== undefined) return json(existing)
      return json({ code: 'document_not_found' }, 404)
    }
    const documentDelete = url.match(/^\/v1\/workspaces\/[^/]+\/documents\/([^/?]+)$/)
    if (documentDelete !== null && init?.method === 'DELETE') {
      documents.deleted?.push(documentDelete[1])
      if (documents.list !== undefined) {
        const list = documents.list as { items: Array<{ id: string }> }
        list.items = list.items.filter((item) => item.id !== documentDelete[1])
      }
      return new Response(null, { status: 204 })
    }
    const reindexMatch = url.match(/^\/v1\/workspaces\/[^/]+\/documents\/([^/?]+)\/reindex$/)
    if (reindexMatch !== null && init?.method === 'POST') {
      const id = reindexMatch[1]
      const list = documents.list as { items: Array<Record<string, unknown>> } | undefined
      const existing = list?.items.find((item) => item.id === id)
      return json({ ...existing, status: 'processing' }, 202)
    }
    if (url.startsWith('/v1/documents/search')) {
      return json(documents.search ?? { items: [], total: 0 })
    }
    if (url === '/v1/processing-runs/stream') {
      const encoder = new TextEncoder()
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          processingStreams.push(controller)
          if (init?.signal?.aborted) {
            controller.close()
            return
          }
          const snapshot = {
            type: 'snapshot',
            ...((processingResponses.runs ?? { items: [], total: 0 }) as {
              items: unknown[]
              total: number
            }),
          }
          controller.enqueue(encoder.encode(`data: ${JSON.stringify(snapshot)}\n\n`))
          init?.signal?.addEventListener('abort', () => {
            try {
              controller.close()
            } catch {
              // Already closed.
            }
          })
        },
      })
      return new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream' },
      })
    }
    if (url === '/v1/processing-runs' || url.startsWith('/v1/processing-runs?')) {
      return json(processingResponses.runs ?? { items: [], total: 0 })
    }
    if (url === '/v1/workspaces/workspace-1/documents' && init?.method === 'POST') {
      return uploadResponse ?? json({
        id: 'document-1',
        workspace_id: workspace.id,
        original_filename: 'context.pdf',
        detected_media_type: 'application/pdf',
        size_bytes: 18,
        sha256: 'a'.repeat(64),
        status: 'ready',
        created_by_user_id: user.id,
        created_at: '2026-09-24T08:00:00Z',
        duplicate: false,
      }, 201)
    }
    const ownerMemberPut = url.match(/^\/v1\/workspaces\/[^/]+\/members\/([^/]+)$/)
    if (ownerMemberPut !== null && init?.method === 'PUT') {
      return json({
        user_id: ownerMemberPut[1],
        username: 'nada',
        role: 'editor',
        granted_by_user_id: user.id,
        created_at: '2026-09-23T08:00:00Z',
        updated_at: '2026-09-23T09:00:00Z',
      })
    }
    if (url === '/v1/workspaces/workspace-1/members') {
      return json(members.list ?? { items: [] })
    }
    if (url.startsWith('/v1/admin/users')) {
      return json({
        items: [
          {
            id: 'user-second',
            username: 'workspace-owner',
            role: 'user',
            is_active: true,
            created_at: '2026-09-23T08:00:00Z',
          },
          {
            id: 'user-admin-entry',
            username: 'root',
            role: 'admin',
            is_active: true,
            created_at: '2026-09-23T08:00:00Z',
          },
        ],
        total: 2,
        offset: 0,
        limit: 50,
      })
    }
    throw new Error(`Unexpected request: ${url}`)
  })
  vi.stubGlobal('fetch', fetchMock)
  return Object.assign(fetchMock, { refreshes, logouts, pushProcessingActivity })
}

export function stubViewport(
  { desktop = false, prefersDark = false }: { desktop?: boolean; prefersDark?: boolean } = {},
) {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches:
      (desktop && query === '(min-width: 1024px)') ||
      (prefersDark && query.includes('prefers-color-scheme: dark')),
    media: query,
    onchange: null,
    addListener: () => undefined,
    removeListener: () => undefined,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    dispatchEvent: () => false,
  }))
}

export async function signIn(
  user: ReturnType<typeof userEvent.setup>,
  username = 'maya',
  password = 'correct horse battery staple',
) {
  await user.type(await screen.findByLabelText('Username'), username)
  await user.type(await screen.findByLabelText('Password'), password)
  await user.click(screen.getByRole('button', { name: 'Continue' }))
}

export function makeDocument(overrides: Record<string, unknown> = {}) {
  const base = {
    id: 'document-1',
    workspace_id: workspace.id,
    original_filename: 'launch-review.pdf',
    detected_media_type: 'application/pdf',
    size_bytes: 2048,
    sha256: 'a'.repeat(64),
    status: 'ready',
    created_by_user_id: 'user-owner',
    created_at: '2026-09-24T08:00:00Z',
    duplicate: false,
  }
  return { ...base, ...overrides } as typeof base & Record<string, unknown>
}
