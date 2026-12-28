import type {
  AdminUserList,
  AdminWorkspaceList,
  AgentChatEvent,
  AgentChatHistoryMessage,
  AgentMessageStartResponse,
  AgentModelSettings,
  AgentModelTestResult,
  AgentModelUpdate,
  AgentRunSummary,
  AgentSessionDetail,
  AgentSessionList,
  AgentSessionSummary,
  ProcessingActivity,
  ProcessingRun,
  ApiKeyList,
  ChunkRegions,
  ConfirmVersionSuggestionInput,
  CreateDocumentRelationInput,
  CreatedApiKey,
  CreatedUser,
  CurrentUser,
  DatabasePreviewResult,
  DatabaseTableDoc,
  DatabaseTestResult,
  DocumentGraph,
  DocumentList,
  DocumentRelationItem,
  DocumentSearchResponse,
  DocumentTextLayer,
  DocumentUpload,
  DocumentVersionGroup,
  DocumentVersionsDetail,
  DocumentVersionSuggestionList,
  GeneratedPassword,
  LinkDocumentVersionInput,
  MemberCandidateList,
  ProblemDetail,
  SessionToken,
  SetupStatus,
  UpdateDocumentProfileInput,
  UpdateVersionGroupInput,
  Workspace,
  WorkspaceDatabaseConnection,
  WorkspaceList,
  WorkspaceMember,
  WorkspaceMemberList,
  WorkspaceRole,
} from './types'
import {
  SESSION_STORAGE_KEY,
  clearSession,
  readSession,
  writeSession,
  type StoredSession,
} from './session'

const configuredBaseUrl = import.meta.env.VITE_API_BASE_URL?.trim() ?? ''
const API_BASE_URL = configuredBaseUrl.replace(/\/$/, '')

const REFRESH_AT_FRACTION = 0.8

export class ApiError extends Error {
  readonly status: number
  readonly code: string | null
  readonly fieldErrors: ProblemDetail['errors']

  constructor(status: number, problem: ProblemDetail | null) {
    super(problem?.detail ?? problem?.title ?? `Request failed with status ${status}`)
    this.name = 'ApiError'
    this.status = status
    this.code = problem?.code ?? null
    this.fieldErrors = problem?.errors ?? []
  }
}

interface RequestOptions extends Omit<RequestInit, 'headers'> {
  headers?: Record<string, string>
  anonymous?: boolean
}

interface PageOptions {
  offset?: number
  limit?: number
  signal?: AbortSignal
}

interface UserPageOptions extends PageOptions {
  search?: string
}

let accessToken: string | null = null
let refreshToken: string | null = null
let sessionLostHandler: (() => void) | null = null
let refreshTimer: ReturnType<typeof setTimeout> | null = null
let refreshInFlight: Promise<boolean> | null = null
let accessExpiresAt = 0
let accessLifetimeMs = 0

/** Load whatever session the tab already holds. Call once, before rendering. */
export function restoreSession(): boolean {
  const session = readSession()
  if (session === null) return false
  accessToken = session.accessToken
  refreshToken = session.refreshToken
  accessExpiresAt = session.expiresAt ?? 0
  accessLifetimeMs = session.lifetimeMs ?? 0
  return true
}

export function hasSession(): boolean {
  return accessToken !== null
}

/**
 * Register what happens when the session cannot be renewed.
 *
 * The app passes a function that returns to the sign-in screen; without one,
 * a dead session simply clears itself and the next request fails as it did
 * before refresh tokens existed.
 */
export function setSessionLostHandler(handler: (() => void) | null): void {
  sessionLostHandler = handler
}

/**
 * Store a freshly minted pair and schedule its renewal.
 *
 * A session with no refresh token (a seeded test session, or a server that
 * predates this feature) is still usable -- it just ends at the first 401.
 */
export function applyTokens(access: string, refresh: string | null, expiresIn?: number): void {
  accessToken = access
  refreshToken = refresh
  accessLifetimeMs = expiresIn === undefined ? 0 : expiresIn * 1_000
  accessExpiresAt = accessLifetimeMs === 0 ? 0 : Date.now() + accessLifetimeMs
  if (refresh === null) clearSession()
  writeSession({
    accessToken: access,
    refreshToken: refresh,
    expiresAt: accessExpiresAt === 0 ? undefined : accessExpiresAt,
    lifetimeMs: accessLifetimeMs === 0 ? undefined : accessLifetimeMs,
  })
  scheduleRefresh(expiresIn)
}

/** Drop every credential, cancel the renewal, and forget the tab's copy. */
export function clearTokens(): void {
  accessToken = null
  refreshToken = null
  accessExpiresAt = 0
  accessLifetimeMs = 0
  cancelRefresh()
  clearSession()
}

function scheduleRefresh(expiresIn: number | undefined): void {
  cancelRefresh()
  if (refreshToken === null || expiresIn === undefined || expiresIn <= 0) return
  const delayMs = Math.max(1_000, Math.floor(expiresIn * REFRESH_AT_FRACTION * 1_000))
  refreshTimer = setTimeout(() => {
    refreshTimer = null
    void refreshSession()
  }, delayMs)
}

async function ensureFreshToken(): Promise<void> {
  if (refreshToken === null || accessExpiresAt === 0 || accessLifetimeMs === 0) return
  const remainingMs = accessExpiresAt - Date.now()
  if (remainingMs > accessLifetimeMs * (1 - REFRESH_AT_FRACTION)) return
  await refreshSession()
}

function cancelRefresh(): void {
  if (refreshTimer !== null) {
    clearTimeout(refreshTimer)
    refreshTimer = null
  }
}

function adoptStoredSession(session: StoredSession): void {
  accessToken = session.accessToken
  refreshToken = session.refreshToken
  accessExpiresAt = session.expiresAt ?? 0
  accessLifetimeMs = session.lifetimeMs ?? 0
}

async function withRefreshLock<T>(run: () => Promise<T>): Promise<T> {
  if (typeof navigator === 'undefined' || navigator.locks === undefined) return run()
  return navigator.locks.request('retriv-session-refresh', run)
}

function refreshSession(): Promise<boolean> {
  if (refreshInFlight !== null) return refreshInFlight

  if (refreshToken === null) return Promise.resolve(false)
  const seenAccess = accessToken

  refreshInFlight = withRefreshLock(async () => {
    const stored = readSession()
    if (stored === null || stored.refreshToken === null) {
      clearTokens()
      sessionLostHandler?.()
      return false
    }
    if (stored.accessToken !== seenAccess || stored.refreshToken !== refreshToken) {
      adoptStoredSession(stored)
      return true
    }

    const presented = refreshToken
    const response = await fetch(`${API_BASE_URL}/v1/auth/refresh`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ refresh_token: presented }),
      cache: 'no-store',
    })
    if (!response.ok) throw new ApiError(response.status, await readProblem(response))
    const body = (await response.json()) as SessionToken
    applyTokens(body.access_token, body.refresh_token ?? null, body.expires_in)
    return true
  })
    .catch(() => {
      clearTokens()
      sessionLostHandler?.()
      return false
    })
    .finally(() => {
      refreshInFlight = null
    })

  return refreshInFlight
}

if (typeof window !== 'undefined') {
  window.addEventListener('storage', (event) => {
    if (event.key !== SESSION_STORAGE_KEY) return
    if (event.newValue === null) {
      const hadSession = accessToken !== null || refreshToken !== null
      accessToken = null
      refreshToken = null
      accessExpiresAt = 0
      accessLifetimeMs = 0
      cancelRefresh()
      if (hadSession) sessionLostHandler?.()
      return
    }
    const stored = readSession()
    if (stored === null) return
    adoptStoredSession(stored)
    cancelRefresh()
    if (
      stored.refreshToken !== null &&
      stored.expiresAt !== undefined &&
      stored.lifetimeMs !== undefined
    ) {
      const remainingMs = Math.max(0, stored.expiresAt - Date.now())
      if (remainingMs > 0) scheduleRefresh(remainingMs / 1_000)
    }
  })
}

async function readProblem(response: Response): Promise<ProblemDetail | null> {
  const isJson = response.headers.get('content-type')?.includes('json') ?? false
  if (!isJson) return null
  try {
    return (await response.json()) as ProblemDetail
  } catch {
    return null
  }
}

async function send(path: string, options: RequestOptions): Promise<Response> {
  const { anonymous = false, headers: extraHeaders, ...rest } = options
  const build = (token: string | null) => {
    const headers = new Headers(extraHeaders)
    headers.set('Accept', 'application/json')
    if (!anonymous && token !== null) {
      headers.set('Authorization', `Bearer ${token}`)
    }
    return { ...rest, headers, cache: 'no-store' as const }
  }

  if (!anonymous) await ensureFreshToken()
  const presented = accessToken
  let response = await fetch(`${API_BASE_URL}${path}`, build(presented))
  if (response.status !== 401 || anonymous) return response

  if (accessToken !== null && accessToken !== presented) {
    return fetch(`${API_BASE_URL}${path}`, build(accessToken))
  }

  const renewed = await refreshSession()
  if (!renewed) return response
  return fetch(`${API_BASE_URL}${path}`, build(accessToken))
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const response = await send(path, options)

  if (response.status === 204) return undefined as T

  const isJson = response.headers.get('content-type')?.includes('json') ?? false
  const payload = isJson ? ((await response.json()) as unknown) : null
  if (!response.ok) {
    throw new ApiError(response.status, payload as ProblemDetail | null)
  }
  return payload as T
}

function jsonOptions(body: unknown): Pick<RequestOptions, 'body' | 'headers'> {
  return {
    body: JSON.stringify(body),
    headers: { 'Content-Type': 'application/json' },
  }
}

function adminMemberPath(workspaceId: string, userId?: string): string {
  const base = `/v1/admin/workspaces/${encodeURIComponent(workspaceId)}/members`
  return userId === undefined ? base : `${base}/${encodeURIComponent(userId)}`
}

function ownerMemberPath(workspaceId: string, userId?: string): string {
  const base = `/v1/workspaces/${encodeURIComponent(workspaceId)}/members`
  return userId === undefined ? base : `${base}/${encodeURIComponent(userId)}`
}

export const api = {
  setupStatus(signal?: AbortSignal): Promise<SetupStatus> {
    return request<SetupStatus>('/v1/setup/status', { anonymous: true, signal })
  },

  async setupAdmin(username: string, password: string): Promise<SessionToken> {
    const session = await request<SessionToken>('/v1/setup/admin', {
      method: 'POST',
      ...jsonOptions({ username, password }),
      anonymous: true,
    })
    applyTokens(session.access_token, session.refresh_token ?? null, session.expires_in)
    return session
  },

  async login(username: string, password: string): Promise<SessionToken> {
    const form = new URLSearchParams({ username, password })
    const session = await request<SessionToken>('/v1/auth/token', {
      method: 'POST',
      body: form,
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      anonymous: true,
    })
    applyTokens(session.access_token, session.refresh_token ?? null, session.expires_in)
    return session
  },

  /**
   * End the session on the server, then forget it here.
   *
   * Best-effort on purpose: a network failure must not keep a user signed in
   * on their own screen. The local credential is dropped either way.
   */
  async logout(): Promise<void> {
    const presented = refreshToken
    clearTokens()
    if (presented === null) return
    try {
      await fetch(`${API_BASE_URL}/v1/auth/logout`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify({ refresh_token: presented }),
        cache: 'no-store',
      })
    } catch {
      return
    }
  },

  me(signal?: AbortSignal): Promise<CurrentUser> {
    return request<CurrentUser>('/v1/auth/me', { signal })
  },

  listWorkspaces(options: PageOptions = {}): Promise<WorkspaceList> {
    const params = new URLSearchParams({
      offset: String(options.offset ?? 0),
      limit: String(options.limit ?? 100),
    })
    return request<WorkspaceList>(`/v1/workspaces?${params}`, { signal: options.signal })
  },

  listAdminWorkspaces(options: PageOptions = {}): Promise<AdminWorkspaceList> {
    const params = new URLSearchParams({
      offset: String(options.offset ?? 0),
      limit: String(options.limit ?? 100),
    })
    return request<AdminWorkspaceList>(`/v1/admin/workspaces?${params}`, {
      signal: options.signal,
    })
  },

  uploadDocument(workspaceId: string, file: File, signal?: AbortSignal): Promise<DocumentUpload> {
    const form = new FormData()
    form.append('file', file)
    return request<DocumentUpload>(`/v1/workspaces/${encodeURIComponent(workspaceId)}/documents`, {
      method: 'POST',
      body: form,
      signal,
    })
  },

  listDocuments(workspaceId: string, options: PageOptions = {}): Promise<DocumentList> {
    const { offset, limit, signal } = options
    const query = new URLSearchParams()
    if (offset !== undefined) query.set('offset', String(offset))
    if (limit !== undefined) query.set('limit', String(limit))
    const search = query.toString()
    return request<DocumentList>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents${search === '' ? '' : `?${search}`}`,
      { signal },
    )
  },

  getDocument(
    workspaceId: string,
    documentId: string,
    signal?: AbortSignal,
  ): Promise<DocumentUpload> {
    return request<DocumentUpload>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/${encodeURIComponent(documentId)}`,
      { signal },
    )
  },

  /**
   * The source regions behind one cited chunk, for the PDF overlay.
   */
  getChunkRegions(
    workspaceId: string,
    documentId: string,
    ordinal: number,
    signal?: AbortSignal,
  ): Promise<ChunkRegions> {
    return request<ChunkRegions>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/${encodeURIComponent(documentId)}/chunks/${ordinal}/regions`,
      { signal },
    )
  },

  /**
   * OCR text lines for scanned pages, used when the PDF has no text layer.
   */
  getDocumentTextLayer(
    workspaceId: string,
    documentId: string,
    signal?: AbortSignal,
  ): Promise<DocumentTextLayer> {
    return request<DocumentTextLayer>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/${encodeURIComponent(documentId)}/text-layer`,
      { signal },
    )
  },

  /**
   * Returns 204 as soon as the delete is accepted; the worker removes the
   * vectors and the row afterwards. Documents already being deleted are
   * excluded from listDocuments, so a removed row does not come back.
   */
  deleteDocument(workspaceId: string, documentId: string): Promise<void> {
    return request<void>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/${encodeURIComponent(documentId)}`,
      { method: 'DELETE' },
    )
  },

  /**
   * Queue a fresh extraction with the current pipeline. Owner-only: the API
   * answers 403 for an editor and 409 while another run is in flight, and the
   * 202 body carries the document in its new processing state.
   */
  reindexDocument(workspaceId: string, documentId: string): Promise<DocumentUpload> {
    return request<DocumentUpload>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/${encodeURIComponent(documentId)}/reindex`,
      { method: 'POST' },
    )
  },

  /**
   * The original file as a Blob, for inline preview.
   *
   * This bypasses `request`: that helper always asks for JSON and throws away
   * a body it cannot parse, while this response is the document itself. The
   * Authorization header is what makes it work from an <iframe> at all -- a
   * browser-driven frame cannot carry one.
   */
  async fetchDocumentBlob(
    workspaceId: string,
    documentId: string,
    signal?: AbortSignal,
  ): Promise<Blob> {
    const path = `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/${encodeURIComponent(documentId)}/download?disposition=inline`
    const response = await send(path, { headers: { Accept: '*/*' }, signal })
    if (!response.ok) throw new ApiError(response.status, await readProblem(response))
    return response.blob()
  },

  listProcessingActivity(
    options?: { today?: boolean; signal?: AbortSignal },
  ): Promise<ProcessingActivity> {
    const path = options?.today === true ? '/v1/processing-runs?today=true' : '/v1/processing-runs'
    return request<ProcessingActivity>(path, { signal: options?.signal })
  },

  searchDocuments(options: {
    query: string
    limit?: number
    signal?: AbortSignal
  }): Promise<DocumentSearchResponse> {
    const params = new URLSearchParams({ q: options.query })
    if (options.limit !== undefined) params.set('limit', String(options.limit))
    return request<DocumentSearchResponse>(`/v1/documents/search?${params}`, {
      signal: options.signal,
    })
  },

  listVersionSuggestions(
    workspaceId: string,
    options?: {
      status?: 'pending' | 'confirmed' | 'dismissed'
      documentId?: string
      signal?: AbortSignal
    },
  ): Promise<DocumentVersionSuggestionList> {
    const params = new URLSearchParams()
    if (options?.status !== undefined) params.set('status', options.status)
    if (options?.documentId !== undefined) params.set('document_id', options.documentId)
    const qs = params.toString()
    const path = `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/version-suggestions${qs ? `?${qs}` : ''}`
    return request<DocumentVersionSuggestionList>(path, { signal: options?.signal })
  },

  confirmVersionSuggestion(
    workspaceId: string,
    suggestionId: string,
    input: ConfirmVersionSuggestionInput = {},
  ): Promise<DocumentVersionGroup> {
    return request<DocumentVersionGroup>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/version-suggestions/${encodeURIComponent(suggestionId)}/confirm`,
      {
        method: 'POST',
        ...jsonOptions(input),
      },
    )
  },

  dismissVersionSuggestion(workspaceId: string, suggestionId: string): Promise<void> {
    return request<void>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/version-suggestions/${encodeURIComponent(suggestionId)}/dismiss`,
      { method: 'POST' },
    )
  },

  getDocumentVersions(
    workspaceId: string,
    documentId: string,
    signal?: AbortSignal,
  ): Promise<DocumentVersionsDetail> {
    return request<DocumentVersionsDetail>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/${encodeURIComponent(documentId)}/versions`,
      { signal },
    )
  },

  linkDocumentVersion(
    workspaceId: string,
    documentId: string,
    input: LinkDocumentVersionInput,
  ): Promise<DocumentVersionsDetail> {
    return request<DocumentVersionsDetail>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/${encodeURIComponent(documentId)}/versions/link`,
      {
        method: 'POST',
        ...jsonOptions(input),
      },
    )
  },

  unlinkDocumentVersion(workspaceId: string, documentId: string): Promise<void> {
    return request<void>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/${encodeURIComponent(documentId)}/versions`,
      { method: 'DELETE' },
    )
  },

  updateVersionGroup(
    workspaceId: string,
    groupId: string,
    input: UpdateVersionGroupInput,
  ): Promise<DocumentVersionGroup> {
    return request<DocumentVersionGroup>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/version-groups/${encodeURIComponent(groupId)}`,
      {
        method: 'PATCH',
        ...jsonOptions(input),
      },
    )
  },

  enrichDocument(workspaceId: string, documentId: string): Promise<DocumentVersionsDetail> {
    return request<DocumentVersionsDetail>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/${encodeURIComponent(documentId)}/enrich`,
      { method: 'POST' },
    )
  },

  updateDocumentProfile(
    workspaceId: string,
    documentId: string,
    input: UpdateDocumentProfileInput,
  ): Promise<DocumentVersionsDetail> {
    return request<DocumentVersionsDetail>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/${encodeURIComponent(documentId)}/profile`,
      {
        method: 'PATCH',
        ...jsonOptions(input),
      },
    )
  },

  /** Everything the Obsidian-style graph needs, in one workspace-scoped read. */
  getDocumentGraph(workspaceId: string, signal?: AbortSignal): Promise<DocumentGraph> {
    return request<DocumentGraph>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/graph`,
      { signal },
    )
  },

  createDocumentRelation(
    workspaceId: string,
    input: CreateDocumentRelationInput,
  ): Promise<DocumentRelationItem> {
    return request<DocumentRelationItem>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/relations`,
      {
        method: 'POST',
        ...jsonOptions(input),
      },
    )
  },

  deleteDocumentRelation(workspaceId: string, relationId: string): Promise<void> {
    return request<void>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/documents/relations/${encodeURIComponent(relationId)}`,
      { method: 'DELETE' },
    )
  },

  listAgentSessions(
    options?: { includeArchived?: boolean; offset?: number; limit?: number; signal?: AbortSignal },
  ): Promise<AgentSessionList> {
    const params = new URLSearchParams()
    if (options?.includeArchived) params.set('include_archived', 'true')
    if (options?.offset !== undefined) params.set('offset', String(options.offset))
    if (options?.limit !== undefined) params.set('limit', String(options.limit))
    const qs = params.toString()
    return request<AgentSessionList>(`/v1/agent/sessions${qs ? `?${qs}` : ''}`, {
      signal: options?.signal,
    })
  },

  createAgentSession(title?: string): Promise<AgentSessionSummary> {
    return request<AgentSessionSummary>('/v1/agent/sessions', {
      method: 'POST',
      ...jsonOptions(title ? { title } : {}),
    })
  },

  getAgentSession(sessionId: string, signal?: AbortSignal): Promise<AgentSessionDetail> {
    return request<AgentSessionDetail>(
      `/v1/agent/sessions/${encodeURIComponent(sessionId)}`,
      { signal },
    )
  },

  updateAgentSession(
    sessionId: string,
    input: { title?: string; archived?: boolean },
  ): Promise<AgentSessionSummary> {
    return request<AgentSessionSummary>(
      `/v1/agent/sessions/${encodeURIComponent(sessionId)}`,
      {
        method: 'PATCH',
        ...jsonOptions(input),
      },
    )
  },

  deleteAgentSession(sessionId: string): Promise<void> {
    return request<void>(`/v1/agent/sessions/${encodeURIComponent(sessionId)}`, {
      method: 'DELETE',
    })
  },

  startAgentMessage(
    sessionId: string,
    message: string,
    signal?: AbortSignal,
  ): Promise<AgentMessageStartResponse> {
    return request<AgentMessageStartResponse>(
      `/v1/agent/sessions/${encodeURIComponent(sessionId)}/messages`,
      {
        method: 'POST',
        signal,
        ...jsonOptions({ message }),
      },
    )
  },

  cancelAgentRun(runId: string): Promise<AgentRunSummary> {
    return request<AgentRunSummary>(
      `/v1/agent/runs/${encodeURIComponent(runId)}/cancel`,
      { method: 'POST' },
    )
  },

  listAdminUsers(options: UserPageOptions = {}): Promise<AdminUserList> {
    const params = new URLSearchParams({
      offset: String(options.offset ?? 0),
      limit: String(options.limit ?? 100),
    })
    const search = options.search?.trim() ?? ''
    if (search !== '') params.set('search', search)
    return request<AdminUserList>(`/v1/admin/users?${params}`, { signal: options.signal })
  },

  createUser(username: string, role: 'admin' | 'user'): Promise<CreatedUser> {
    return request<CreatedUser>('/v1/admin/users', {
      method: 'POST',
      ...jsonOptions({ username, role }),
    })
  },

  resetPassword(userId: string): Promise<GeneratedPassword> {
    return request<GeneratedPassword>(
      `/v1/admin/users/${encodeURIComponent(userId)}/password`,
      { method: 'POST' },
    )
  },

  deleteAdminUser(userId: string): Promise<void> {
    return request<void>(`/v1/admin/users/${encodeURIComponent(userId)}`, { method: 'DELETE' })
  },

  createWorkspace(payload: {
    slug: string
    name: string
    description: string | null
    owner_user_id: string
  }): Promise<Workspace> {
    return request<Workspace>('/v1/admin/workspaces', {
      method: 'POST',
      ...jsonOptions(payload),
    })
  },

  listMembers(workspaceId: string, asAdmin: boolean, signal?: AbortSignal) {
    const path = asAdmin ? adminMemberPath(workspaceId) : ownerMemberPath(workspaceId)
    return request<WorkspaceMemberList>(path, { signal })
  },

  searchMemberCandidates(workspaceId: string, search: string): Promise<MemberCandidateList> {
    const params = new URLSearchParams({ search, limit: '20' })
    return request<MemberCandidateList>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/member-candidates?${params}`,
      {},
    )
  },

  setMemberRole(
    workspaceId: string,
    userId: string,
    role: WorkspaceRole,
    asAdmin: boolean,
  ): Promise<WorkspaceMember> {
    const path = asAdmin
      ? adminMemberPath(workspaceId, userId)
      : ownerMemberPath(workspaceId, userId)
    return request<WorkspaceMember>(path, {
      method: 'PUT',
      ...jsonOptions({ role }),
    })
  },

  removeMember(workspaceId: string, userId: string, asAdmin: boolean): Promise<void> {
    const path = asAdmin
      ? adminMemberPath(workspaceId, userId)
      : ownerMemberPath(workspaceId, userId)
    return request<void>(path, { method: 'DELETE' })
  },

  listApiKeys(signal?: AbortSignal): Promise<ApiKeyList> {
    return request<ApiKeyList>('/v1/api-keys', { signal })
  },

  createApiKey(name: string): Promise<CreatedApiKey> {
    return request<CreatedApiKey>('/v1/api-keys', {
      method: 'POST',
      ...jsonOptions({ name }),
    })
  },

  revokeApiKey(keyId: string): Promise<void> {
    return request<void>(`/v1/api-keys/${encodeURIComponent(keyId)}`, { method: 'DELETE' })
  },
}

export function getErrorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message
  if (error instanceof Error && error.name === 'AbortError') return ''
  return 'The request could not be completed. Check the API connection and try again.'
}

export function isUnauthorized(error: unknown): boolean {
  return error instanceof ApiError && error.status === 401
}

export async function streamAgentChat(input: {
  message: string
  history: AgentChatHistoryMessage[]
  sessionId: string
  resumeContext?: string
  signal: AbortSignal
  onEvent: (event: AgentChatEvent) => void
}): Promise<void> {
  const response = await send('/v1/agent/chat', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      message: input.message,
      history: input.history,
      session_id: input.sessionId,
      resume_context: input.resumeContext,
    }),
    signal: input.signal,
  })
  if (!response.ok) {
    const isJson = response.headers.get('content-type')?.includes('json') ?? false
    const payload = isJson ? ((await response.json()) as unknown) : null
    throw new ApiError(response.status, payload as ProblemDetail | null)
  }
  await consumeAgentEventStream(response, input.onEvent)
}

export async function streamAgentRunEvents(input: {
  runId: string
  afterSeq?: number
  signal?: AbortSignal
  onEvent: (event: AgentChatEvent) => void
}): Promise<void> {
  const afterSeq = input.afterSeq ?? 0
  const path = `/v1/agent/runs/${encodeURIComponent(input.runId)}/events?after_seq=${afterSeq}`
  const response = await send(path, {
    method: 'GET',
    headers: { Accept: 'text/event-stream' },
    signal: input.signal,
  })
  if (!response.ok) {
    const isJson = response.headers.get('content-type')?.includes('json') ?? false
    const payload = isJson ? ((await response.json()) as unknown) : null
    throw new ApiError(response.status, payload as ProblemDetail | null)
  }
  await consumeAgentEventStream(response, input.onEvent)
}

export interface ProcessingActivityStreamEvent {
  type: 'snapshot'
  items: ProcessingRun[]
  total: number
}

/**
 * Follow the server-pushed processing activity feed.
 *
 * The response is an SSE stream: frames separated by a blank line, JSON on
 * `data:` lines, and `:` comment lines (keepalives) that carry nothing. The
 * promise resolves when the server ends the stream and rejects when the
 * connection fails, so the caller decides whether to reconnect.
 */
export async function streamProcessingActivity(input: {
  signal?: AbortSignal
  onEvent: (event: ProcessingActivityStreamEvent) => void
}): Promise<void> {
  const response = await send('/v1/processing-runs/stream', {
    method: 'GET',
    headers: { Accept: 'text/event-stream' },
    signal: input.signal,
  })
  if (!response.ok) {
    const isJson = response.headers.get('content-type')?.includes('json') ?? false
    const payload = isJson ? ((await response.json()) as unknown) : null
    throw new ApiError(response.status, payload as ProblemDetail | null)
  }
  const body = response.body
  if (body === null) throw new ApiError(response.status, null)

  const reader = body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  function dispatch(frame: string): void {
    for (const rawLine of frame.split('\n')) {
      const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine
      if (line.startsWith(':')) continue
      if (!line.startsWith('data:')) continue
      const payload = line.slice(5).trim()
      if (payload === '') continue
      try {
        input.onEvent(JSON.parse(payload) as ProcessingActivityStreamEvent)
      } catch {
        // Ignore frames that are not valid JSON.
      }
    }
  }

  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      buffer = buffer.replaceAll('\r\n', '\n')
      let boundary = buffer.indexOf('\n\n')
      while (boundary !== -1) {
        dispatch(buffer.slice(0, boundary))
        buffer = buffer.slice(boundary + 2)
        boundary = buffer.indexOf('\n\n')
      }
    }
    buffer += decoder.decode()
    buffer = buffer.replaceAll('\r\n', '\n')
    if (buffer.trim() !== '') dispatch(buffer)
  } finally {
    reader.releaseLock()
  }
}

async function consumeAgentEventStream(
  response: Response,
  onEvent: (event: AgentChatEvent) => void,
): Promise<void> {
  const body = response.body
  if (body === null) throw new ApiError(response.status, null)
  const reader = body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let boundary = buffer.indexOf('\n\n')
    while (boundary !== -1) {
      const frame = buffer.slice(0, boundary)
      buffer = buffer.slice(boundary + 2)
      for (const line of frame.split('\n')) {
        if (!line.startsWith('data:')) continue
        const payload = line.slice(5).trim()
        if (!payload) continue
        try {
          onEvent(JSON.parse(payload) as AgentChatEvent)
        } catch {
        }
      }
      boundary = buffer.indexOf('\n\n')
    }
  }
}

function adminAgentPath(suffix = ''): string {
  return `/v1/admin/agent-model${suffix}`
}

export const agentAdmin = {
  get(signal?: AbortSignal): Promise<AgentModelSettings> {
    return request<AgentModelSettings>(adminAgentPath(), { signal })
  },

  set(update: AgentModelUpdate): Promise<AgentModelSettings> {
    return request<AgentModelSettings>(adminAgentPath(), {
      method: 'PUT',
      ...jsonOptions(update),
    })
  },

  test(update: AgentModelUpdate): Promise<AgentModelTestResult> {
    return request<AgentModelTestResult>(adminAgentPath('/test'), {
      method: 'POST',
      ...jsonOptions(update),
    })
  },
}

export const workspaceDatabases = {
  list(workspaceId: string, signal?: AbortSignal): Promise<WorkspaceDatabaseConnection[]> {
    return request<WorkspaceDatabaseConnection[]>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/databases`,
      { signal },
    )
  },

  create(
    workspaceId: string,
    payload: {
      name: string
      dsn: string
      description?: string
      allowed_schemas?: string[]
      denied_columns?: string[]
      default_rules?: string
    },
  ): Promise<WorkspaceDatabaseConnection> {
    return request<WorkspaceDatabaseConnection>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/databases`,
      { method: 'POST', ...jsonOptions(payload) },
    )
  },

  update(
    workspaceId: string,
    connectionId: string,
    payload: Record<string, unknown>,
  ): Promise<WorkspaceDatabaseConnection> {
    return request<WorkspaceDatabaseConnection>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/databases/${encodeURIComponent(connectionId)}`,
      { method: 'PATCH', ...jsonOptions(payload) },
    )
  },

  remove(workspaceId: string, connectionId: string): Promise<void> {
    return request<void>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/databases/${encodeURIComponent(connectionId)}`,
      { method: 'DELETE' },
    )
  },

  test(workspaceId: string, connectionId: string): Promise<DatabaseTestResult> {
    return request<DatabaseTestResult>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/databases/${encodeURIComponent(connectionId)}/test`,
      { method: 'POST' },
    )
  },

  introspect(workspaceId: string, connectionId: string): Promise<DatabaseTableDoc[]> {
    return request<DatabaseTableDoc[]>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/databases/${encodeURIComponent(connectionId)}/introspect`,
      { method: 'POST' },
    )
  },

  listTables(
    workspaceId: string,
    connectionId: string,
    signal?: AbortSignal,
  ): Promise<DatabaseTableDoc[]> {
    return request<DatabaseTableDoc[]>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/databases/${encodeURIComponent(connectionId)}/tables`,
      { signal },
    )
  },

  updateTableDoc(
    workspaceId: string,
    connectionId: string,
    tableDocId: string,
    payload: {
      is_exposed?: boolean
      business_summary?: string
      grain?: string
      caveats?: string
    },
  ): Promise<DatabaseTableDoc> {
    return request<DatabaseTableDoc>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/databases/${encodeURIComponent(connectionId)}/tables/${encodeURIComponent(tableDocId)}`,
      { method: 'PATCH', ...jsonOptions(payload) },
    )
  },

  previewQuery(
    workspaceId: string,
    connectionId: string,
    sql: string,
    limit = 50,
  ): Promise<DatabasePreviewResult> {
    return request<DatabasePreviewResult>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/databases/${encodeURIComponent(connectionId)}/query`,
      { method: 'POST', ...jsonOptions({ sql, limit }) },
    )
  },
}
