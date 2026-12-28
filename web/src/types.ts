export type PlatformRole = 'admin' | 'user' | string
export type WorkspaceRole = 'owner' | 'editor' | 'viewer'
export type AppRoute = '/dashboard' | '/upload-context'
export type DashboardView =
  | 'chat'
  | 'overview'
  | 'documents'
  | 'databases'
  | 'members'
  | 'admin-overview'
  | 'api-keys'
  | 'users'
  | 'agent-model'
  | 'help'

export interface SessionToken {
  access_token: string
  token_type: 'bearer'
  expires_in: number
  /** Present on every real response; absent only in older mocks. */
  refresh_token?: string
  refresh_expires_in?: number
}

export interface SetupStatus {
  needs_admin: boolean
  setup_allowed: boolean
}

export interface CurrentUser {
  id: string
  username: string
  role: PlatformRole
  is_active: boolean
}

export interface Workspace {
  id: string
  slug: string
  name: string
  description: string | null
  created_at: string
  membership_role: WorkspaceRole | null
  member_count: number
  can_upload: boolean
  can_download: boolean
  can_search_context: boolean
  can_manage_members: boolean
  /**
   * Deleting a document is a membership decision only. Do not widen this
   * with an isAdmin check: the API resolves document permissions through
   * the caller's membership and has no platform-admin bypass, so an
   * administrator without one would be offered a button that 404s.
   */
  can_delete: boolean
}

export interface WorkspaceList {
  items: Workspace[]
  total: number
  offset: number
  limit: number
}

export interface AdminWorkspace {
  id: string
  slug: string
  name: string
  description: string | null
  created_at: string
  member_count: number
  members: WorkspaceMember[]
}

export interface AdminWorkspaceList {
  items: AdminWorkspace[]
  total: number
  offset: number
  limit: number
}

export type VersionRelationKind = 'supersedes' | 'periodic_series'

export interface DocumentEntity {
  name: string
  type: string
  aliases: string[]
}

export interface DocumentProfile {
  status: string
  title: string | null
  doc_category: string
  doc_subtype: string | null
  language: string | null
  primary_entities: DocumentEntity[]
  counterparties: DocumentEntity[]
  period_label: string | null
  effective_date: string | null
  document_number: string | null
  version_label: string | null
  summary: string | null
  topics: string[]
  model: string | null
  updated_at: string | null
}

export interface DocumentVersionSignal {
  group_id: string
  group_name: string
  relation_kind: VersionRelationKind
  version_rank: number
  version_count: number
  is_latest: boolean
  is_superseded: boolean
  latest_document_id: string
  latest_filename: string
  latest_period_label: string | null
  version_note: string | null
}

export interface DocumentVersionMember {
  document_id: string
  filename: string
  title: string | null
  period_label: string | null
  effective_date: string | null
  version_label: string | null
  version_rank: number
  is_latest: boolean
  version_note: string | null
  linked_at: string
  created_at: string
}

export interface DocumentVersionGroup {
  group_id: string
  name: string
  relation_kind: VersionRelationKind
  members: DocumentVersionMember[]
}

export interface VersionSuggestionDoc {
  document_id: string
  filename: string
  title: string | null
  doc_category: string | null
  doc_subtype: string | null
  period_label: string | null
  effective_date: string | null
  version_label: string | null
  primary_entities: string[]
  created_at: string
}

export interface DocumentVersionSuggestion {
  id: string
  workspace_id: string
  document_a: VersionSuggestionDoc
  document_b: VersionSuggestionDoc
  suggested_newer_document_id: string
  suggested_relation: VersionRelationKind
  confidence: number
  reasons: string[]
  status: string
  created_at: string
  resolved_at: string | null
}

export interface DocumentVersionSuggestionList {
  items: DocumentVersionSuggestion[]
  total: number
}

export interface DocumentVersionsDetail {
  document_id: string
  workspace_id: string
  profile: DocumentProfile | null
  group: DocumentVersionGroup | null
  pending_suggestions: DocumentVersionSuggestion[]
}

export interface ConfirmVersionSuggestionInput {
  relation_kind?: VersionRelationKind
  newer_document_id?: string
  group_name?: string
}

export interface LinkDocumentVersionInput {
  related_document_id: string
  direction?: 'newer' | 'older'
  relation_kind?: VersionRelationKind
  group_name?: string
  version_note?: string
}

export interface UpdateVersionGroupInput {
  name?: string
  relation_kind?: VersionRelationKind
  /** Oldest-to-newest list of document ids. */
  member_order?: string[]
  /** Re-derive member order from each document's effective date. */
  sort_by?: 'chronological'
}

export interface UpdateDocumentProfileInput {
  effective_date?: string | null
  period_label?: string | null
}

export interface DocumentUpload {
  id: string
  workspace_id: string
  original_filename: string
  detected_media_type: string
  size_bytes: number
  sha256: string
  status: string
  /** Null for a record ingested from an external system rather than uploaded. */
  created_by_user_id: string | null
  created_at: string
  duplicate: boolean
  /** Zero unless this is a row-stored file (CSV, XLSX or JSON). */
  row_count: number
  profile?: DocumentProfile | null
  version?: DocumentVersionSignal | null
  pending_version_suggestions?: number
}

export interface DocumentList {
  items: DocumentUpload[]
  total: number
  offset: number
  limit: number
}

export interface DocumentSourceRegion {
  page_no: number | null
  bbox: [number, number, number, number] | null
  kind: string
  ref: string
  anchor: string
  text: string
}

export interface ChunkRegions {
  regions: DocumentSourceRegion[]
}

export interface PageTextLine {
  text: string
  bbox: [number, number, number, number]
}

export interface PageTextLayer {
  page_no: number
  lines: PageTextLine[]
}

export interface DocumentTextLayer {
  pages: PageTextLayer[]
}

export interface ProcessingRun {
  id: string
  workspace_id: string
  document_id: string
  filename: string | null
  job_kind: string
  status: string
  attempts: number
  chunk_count: number
  embedded_chunk_count: number
  row_count: number
  created_at: string
  started_at: string | null
  completed_at: string | null
}

export interface ProcessingActivity {
  items: ProcessingRun[]
  total: number
}

export interface DocumentSearchHit {
  document_id: string
  workspace_id: string
  workspace_name: string
  filename: string
  media_type: string
  size_bytes: number
  status: string
  row_count: number
  created_at: string
  title?: string | null
  doc_category?: string | null
  doc_subtype?: string | null
  primary_entities?: string[]
  period_label?: string | null
  version?: DocumentVersionSignal | null
}

export interface DocumentSearchResponse {
  items: DocumentSearchHit[]
  total: number
}

export interface AdminUser {
  id: string
  username: string
  role: PlatformRole
  is_active: boolean
  created_at: string
}

export interface AdminUserList {
  items: AdminUser[]
  total: number
  offset: number
  limit: number
}

export interface CreatedUser {
  id: string
  username: string
  role: PlatformRole
  is_active: boolean
  initial_password: string
}

export interface GeneratedPassword {
  user_id: string
  initial_password: string
}

export interface WorkspaceMember {
  user_id: string
  username: string
  role: WorkspaceRole
  granted_by_user_id: string
  created_at: string
  updated_at: string
}

export interface WorkspaceMemberList {
  items: WorkspaceMember[]
}

export interface MemberCandidate {
  id: string
  username: string
}

export interface MemberCandidateList {
  items: MemberCandidate[]
}

export interface ProblemFieldError {
  field: string
  message: string
}

export interface ProblemDetail {
  title?: string
  detail?: string
  code?: string
  errors?: ProblemFieldError[]
}

export interface OneTimeCredential {
  username: string
  password: string
  reason: 'created' | 'reset'
}

export interface ApiKeySummary {
  id: string
  name: string
  /** Display-only fragment; never enough to reconstruct the key. */
  key_prefix: string
  created_at: string
  last_used_at: string | null
  revoked_at: string | null
}

export interface ApiKeyList {
  items: ApiKeySummary[]
}

export interface CreatedApiKey extends ApiKeySummary {
  /** Plaintext credential, present only in the creation response. */
  key: string
  warning: string
}

export interface AgentProviderInfo {
  key: string
  label: string
  default_model: string
  key_hint: string
}

export interface AgentModelSettings {
  configured: boolean
  provider: string | null
  base_url: string | null
  model: string | null
  api_key_preview: string | null
  last_test_ok: boolean | null
  last_test_model: string | null
  last_tested_at: string | null
  test_error: string | null
  updated_at: string | null
  key_hint: string | null
  available_providers: AgentProviderInfo[]
}

export interface AgentModelUpdate {
  provider: string
  base_url?: string
  model?: string
  api_key?: string
}

export interface AgentModelTestResult {
  ok: boolean
  model: string | null
  error: string | null
}

export interface AgentChatHistoryMessage {
  role: 'user' | 'assistant'
  content: string
}

/** One source an answer actually cites, labelled with its inline `[n]`. */
export interface AgentChatSource {
  index: number
  document_id: string
  workspace_id?: string
  filename: string | null
  ordinal: number
  section_path?: string[]
  page_numbers?: number[]
}

export type VisualKind =
  | 'bar'
  | 'horizontal_bar'
  | 'stacked_bar'
  | 'line'
  | 'area'
  | 'pie'
  | 'donut'
  | 'scatter'
  | 'table'
  | 'kpi'

export interface VisualSeries {
  name: string
  values: Array<number | null>
  color?: string
}

export interface ScatterPoint {
  x: number
  y: number
  label?: string
}

export interface ScatterSeries {
  name: string
  points: ScatterPoint[]
  color?: string
}

export interface TableColumn {
  label: string
  align?: 'left' | 'right' | 'center'
  format?: 'text' | 'number' | 'currency' | 'percent' | 'date'
}

export interface KpiMetric {
  label: string
  value: string
  delta?: string
  tone?: 'neutral' | 'positive' | 'negative'
  note?: string
}

export type TableCell = string | number | boolean | null

export interface AgentVisualSpec {
  id?: string
  kind: VisualKind
  title: string
  subtitle?: string
  x_label?: string
  y_label?: string
  unit?: string
  labels?: string[]
  series?: VisualSeries[]
  scatter_series?: ScatterSeries[]
  columns?: TableColumn[]
  rows?: TableCell[][]
  metrics?: KpiMetric[]
  citations?: number[]
  footnote?: string
}

export interface AgentChatEvent {
  type:
    | 'turn_start'
    | 'message_delta'
    | 'tool_call'
    | 'tool_result'
    | 'visual'
    | 'message'
    | 'final'
    | 'error'
    | 'cancelled'
  seq?: number
  message_id?: string
  sources?: AgentChatSource[]
  visual?: AgentVisualSpec
  visuals?: AgentVisualSpec[]
  name?: string
  arguments?: Record<string, unknown>
  length?: number
  truncated?: boolean
  preview?: string
  content?: string
  message?: string
  retryable?: boolean
  turns_allowed?: number
  replaced?: boolean
  reason?: string
  resume_context?: string
}

export interface AgentRunSummary {
  id: string
  session_id: string
  status: 'running' | 'completed' | 'failed' | 'cancelled'
  last_seq: number
  error_message: string | null
  started_at: string
  completed_at: string | null
}

export interface AgentSessionMessage {
  id: string
  seq: number
  run_id: string | null
  role: 'user' | 'assistant' | 'error'
  content: string
  sources: AgentChatSource[]
  tool_calls: Array<{
    name: string
    arguments: Record<string, unknown>
    preview?: string
    truncated?: boolean
  }>
  visuals?: AgentVisualSpec[]
  created_at: string
}

export interface AgentSessionSummary {
  id: string
  title: string
  summary: string | null
  has_active_run: boolean
  active_run: AgentRunSummary | null
  message_count: number
  created_at: string
  updated_at: string
  archived_at: string | null
}

export interface AgentSessionList {
  items: AgentSessionSummary[]
  total: number
  offset: number
  limit: number
}

export interface AgentSessionDetail extends AgentSessionSummary {
  referenced_docs: Array<{
    document_id: string
    workspace_id: string
    filename: string
  }>
  messages: AgentSessionMessage[]
}

export interface AgentMessageStartResponse {
  session_id: string
  user_message: AgentSessionMessage
  run: AgentRunSummary
}

/** A typed, directed edge between two documents in the same workspace. */
export type DocumentRelationType =
  | 'AMENDS'
  | 'REFERENCES'
  | 'SUPERSEDES'
  | 'EXHIBITS_OF'
  | 'RENEWS'

export type DocumentGraphEdgeKind =
  | 'version_supersedes'
  | 'version_periodic_series'
  | 'relation'
  | 'suggestion'

export interface DocumentGraphNode {
  document_id: string
  filename: string
  title: string | null
  doc_category: string
  doc_subtype: string | null
  period_label: string | null
  effective_date: string | null
  status: string
  primary_entity: string | null
  version_group_id: string | null
  version_group_name: string | null
  version_relation_kind: VersionRelationKind | null
  version_rank: number | null
  version_count: number | null
  is_latest: boolean | null
  is_superseded: boolean
}

export interface DocumentGraphEdge {
  id: string
  kind: DocumentGraphEdgeKind
  source_document_id: string
  target_document_id: string
  relation_type: string
  confidence: number | null
  label: string | null
  group_id: string | null
  relation_id: string | null
  suggestion_id: string | null
  suggested_relation: VersionRelationKind | null
  reasons: string[]
}

export interface DocumentGraph {
  workspace_id: string
  nodes: DocumentGraphNode[]
  edges: DocumentGraphEdge[]
}

export interface CreateDocumentRelationInput {
  source_document_id: string
  target_document_id: string
  relation_type: DocumentRelationType
  evidence_note?: string
}

export interface DocumentRelationItem {
  id: string
  workspace_id: string
  source_document_id: string
  target_document_id: string
  relation_type: DocumentRelationType
  confidence: number
  evidence_note: string | null
  created_at: string
}

export interface DatabaseGlossaryItem {
  term: string
  definition: string
  formula_sql: string
}

export interface DatabaseVerifiedQuery {
  question: string
  sql: string
  notes: string
}

export interface WorkspaceDatabaseConnection {
  id: string
  workspace_id: string
  name: string
  slug: string
  engine: 'postgresql' | 'sqlite'
  description: string
  host_summary: string
  ssl_mode: string
  allowed_schemas: string[]
  allowed_tables: string[]
  denied_columns: string[]
  statement_timeout_ms: number
  max_rows: number
  default_rules: string
  business_glossary: DatabaseGlossaryItem[]
  verified_queries: DatabaseVerifiedQuery[]
  is_enabled: boolean
  table_count: number
  last_tested_at: string | null
  last_test_ok: boolean | null
  last_test_error: string | null
  last_introspected_at: string | null
  created_at: string
  updated_at: string
}

export interface DatabaseTableDoc {
  id: string
  connection_id: string
  schema_name: string
  table_name: string
  table_type: string
  row_estimate: number | null
  is_exposed: boolean
  business_summary: string
  grain: string
  caveats: string
  columns_meta: Array<Record<string, unknown>>
  join_hints: Array<Record<string, unknown>>
  sample_rows: Array<Record<string, unknown>>
  updated_at: string
}

export interface DatabaseTestResult {
  ok: boolean
  error: string | null
  elapsed_ms: number
}

export interface DatabasePreviewResult {
  columns: string[]
  rows: Array<Record<string, unknown>>
  row_count: number
  truncated: boolean
  elapsed_ms: number
}
