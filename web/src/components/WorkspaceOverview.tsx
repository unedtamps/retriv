import { useMemo, type ReactNode } from 'react'
import { ArrowRight, FileUp, LockKeyhole, Plus, RotateCcw, Sparkles } from 'lucide-react'
import { api } from '../api'
import type { ApiResource } from '../hooks/useApiResource'
import { useApiResource } from '../hooks/useApiResource'
import type { WorkspaceDocumentsData } from '../hooks/useWorkspaceDocuments'
import {
  formatBytes,
  formatClock,
  formatDuration,
  formatShortDate,
  isActiveStatus,
  isFailedStatus,
  runStatusLabel,
} from '../lib/visuals'
import { loadChatHistory } from '../lib/chatHistoryStore'
import type { ProcessingRun, Workspace } from '../types'
import { Avatar } from './ui/Avatar'

interface WorkspaceOverviewProps {
  workspace: Workspace
  documents: ApiResource<WorkspaceDocumentsData>
  onUpload: () => void
  onOpenMembers: () => void
  onOpenChat: () => void
  onOpenDocument?: (documentId: string) => void
  onResumeConversation?: (conversationId: string) => void
  onUnauthorized: () => void
}

const ACTIVE_BUCKETS: Array<{ match: string[]; stage: 'queued' | 'fetching' | 'extracting' }> = [
  { match: ['queued'], stage: 'queued' },
  { match: ['fetching', 'awaiting_parser', 'retry_wait'], stage: 'fetching' },
  {
    match: ['extracting', 'describing', 'storing_artifact', 'chunking', 'embedding', 'syncing'],
    stage: 'extracting',
  },
]

const TERMINAL = new Set(['ready', 'failed', 'cancelled', 'unsupported_format'])

function runStateChip(status: string): string {
  if (status === 'ready') return 'border-success/40 bg-success-soft text-success'
  if (TERMINAL.has(status)) return 'border-danger/40 bg-danger-soft text-danger'
  if (status === 'queued') return 'border-line bg-sunken text-ink-muted'
  if (status === 'fetching' || status === 'awaiting_parser' || status === 'retry_wait') {
    return 'border-blue/35 bg-blue-soft text-blue'
  }
  return 'border-accent/35 bg-accent-soft text-accent-ink'
}

function runDotClass(status: string): string {
  if (status === 'ready') return 'bg-success'
  if (TERMINAL.has(status)) return 'bg-danger'
  if (status === 'queued') return 'bg-ink-faint'
  if (status === 'fetching' || status === 'awaiting_parser' || status === 'retry_wait') {
    return 'bg-blue'
  }
  return 'bg-accent'
}

function StatPane({
  label,
  value,
  meta,
  loading = false,
  tone = 'default',
}: {
  label: string
  value: string
  meta: string
  loading?: boolean
  tone?: 'default' | 'danger' | 'accent'
}) {
  const valueClass =
    tone === 'danger' ? 'text-danger' : tone === 'accent' ? 'text-accent-ink' : 'text-ink'
  return (
    <div className="rounded-card border border-line bg-surface px-5 py-4 shadow-card">
      <p className="text-xs font-medium text-ink-muted">{label}</p>
      {loading ? (
        <div className="mt-2 h-7 w-16 animate-pulse rounded-lg bg-sunken" aria-hidden="true" />
      ) : (
        <p className={`mt-1.5 text-2xl font-semibold tracking-[-0.02em] leading-7 ${valueClass}`}>
          {value}
        </p>
      )}
      <p className="mt-1.5 truncate text-xs text-ink-faint">{loading ? 'Loading…' : meta}</p>
    </div>
  )
}

function PaneHead({ label, children }: { label: string; children?: ReactNode }) {
  return (
    <div className="flex items-center gap-2.5 border-b border-line px-5 py-3">
      <p className="text-sm font-medium text-ink">{label}</p>
      <span className="ml-auto">{children}</span>
    </div>
  )
}

function TickBar({ share, tone }: { share: number; tone: 'go' | 'urgent' | 'idle' }) {
  const width = Math.max(0, Math.min(100, Math.round(share * 100)))
  return (
    <div className="relative h-1.5 overflow-hidden rounded-full bg-sunken">
      <span
        className={`block h-full rounded-full ${tone === 'urgent' ? 'bg-accent' : tone === 'go' ? 'bg-success' : 'bg-transparent'}`}
        style={{ width: `${width}%` }}
      />
    </div>
  )
}

export function WorkspaceOverview({
  workspace,
  documents,
  onUpload,
  onOpenMembers,
  onOpenChat,
  onOpenDocument,
  onResumeConversation,
  onUnauthorized,
}: WorkspaceOverviewProps) {
  const items = documents.data?.items ?? []
  const total = documents.data?.total ?? 0
  const initialLoading = !documents.loading ? false : documents.data === null
  const ready = items.filter((document) => document.status === 'ready').length
  const processing = items.filter((document) => isActiveStatus(document.status)).length
  const failed = items.filter((document) => isFailedStatus(document.status)).length
  const storage = items.reduce((sum, document) => sum + document.size_bytes, 0)
  const restricted = workspace.membership_role === null
  const canManage = workspace.can_manage_members

  const weekNew = items.filter(
    (document) => Date.now() - new Date(document.created_at).getTime() < 7 * 24 * 3600 * 1000,
  ).length

  const runsToday = useApiResource(
    (signal) => api.listProcessingActivity({ today: true, signal }),
    [workspace.id],
    { onUnauthorized },
  )
  const workspaceRuns = useMemo(
    () =>
      (runsToday.data?.items ?? [])
        .filter((run) => run.workspace_id === workspace.id && run.job_kind !== 'delete')
        .sort((a, b) => (a.created_at < b.created_at ? 1 : -1)),
    [runsToday.data, workspace.id],
  )
  const bucketOf = (status: string): 'queued' | 'fetching' | 'extracting' | null => {
    for (const bucket of ACTIVE_BUCKETS) {
      if (bucket.match.includes(status)) return bucket.stage
    }
    return null
  }
  const stageCounts = { queued: 0, fetching: 0, extracting: 0 }
  for (const run of workspaceRuns) {
    const stage = bucketOf(run.status)
    if (stage !== null) stageCounts[stage] += 1
  }
  const activeStageTotal = stageCounts.queued + stageCounts.fetching + stageCounts.extracting
  const liveStage =
    (['queued', 'fetching', 'extracting'] as const).find(
      (stage) => stageCounts[stage] > 0,
    ) ?? null
  const queueDepth = stageCounts.queued
  const newestRunAt = workspaceRuns[0]?.created_at ?? null
  const runsMeta =
    newestRunAt === null
      ? 'no activity'
      : new Date(newestRunAt).toDateString() === new Date().toDateString()
        ? 'today'
        : formatShortDate(newestRunAt)

  const questions = useMemo(() => {
    const history = loadChatHistory()
    return history.conversations
      .filter((session) => session.items.some((item) => item.kind === 'user'))
      .sort((a, b) => (a.updatedAt < b.updatedAt ? 1 : -1))
      .slice(0, 5)
      .map((session) => {
        const first = session.items.find((item) => item.kind === 'user')
        return {
          id: session.id,
          question: first?.text ?? session.title,
          when:
            new Date(session.updatedAt).toDateString() === new Date().toDateString()
              ? formatClock(session.updatedAt)
              : formatShortDate(session.updatedAt),
        }
      })
  }, [])

  return (
    <div className="mx-auto max-w-[92rem] px-4 py-6 sm:px-6 lg:px-8 lg:py-8">
      <header className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex min-w-0 items-start gap-3.5">
          <Avatar name={workspace.name} seed={workspace.id} size="lg" className="mt-0.5" />
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <p className="eyebrow">Workspace overview</p>
              <span className="stamp capitalize">{workspace.membership_role ?? 'catalog only'}</span>
            </div>
            <h1 className="mt-1.5 truncate text-xl font-semibold tracking-[-0.02em] text-ink">
              {workspace.name}
            </h1>
            <p className="mt-1.5 max-w-2xl text-sm leading-6 text-ink-muted">
              {restricted
                ? 'This workspace is visible in the catalogue, but its documents and context are available only to members.'
                : workspace.description ?? 'Documents, context and access for this workspace.'}
            </p>
          </div>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          {restricted ? null : (
            <button type="button" className="btn btn-secondary" onClick={onOpenMembers}>
              {canManage ? 'Manage access' : 'View access'}
            </button>
          )}
          {workspace.can_upload ? (
            <button type="button" className="btn btn-primary" onClick={onUpload}>
              <FileUp aria-hidden="true" size={16} strokeWidth={1.65} />
              Upload document
            </button>
          ) : null}
        </div>
      </header>

      {!restricted && documents.error !== null ? (
        <div className="error-note mt-5 items-center justify-between" role="alert">
          <span>Could not load workspace documents: {documents.error}</span>
          <button
            type="button"
            className="btn btn-secondary btn-sm shrink-0"
            onClick={documents.reload}
          >
            <RotateCcw aria-hidden="true" size={13} />
            Retry
          </button>
        </div>
      ) : null}

      <section className="mt-5 grid grid-cols-2 gap-3 lg:grid-cols-4" aria-label="Workspace summary">
        <StatPane
          label="Documents"
          value={restricted ? '—' : String(total)}
          meta={
            restricted
              ? 'members only'
              : weekNew > 0
                ? `+${weekNew} this week`
                : 'no new this week'
          }
          loading={!restricted && initialLoading}
        />
        <StatPane
          label="Ready"
          value={restricted ? '—' : String(ready)}
          meta={failed > 0 ? `${failed} failed · needs review` : 'indexed · searchable'}
          loading={!restricted && initialLoading}
          tone={!restricted && failed > 0 ? 'danger' : 'default'}
        />
        <StatPane
          label="Processing"
          value={restricted ? '—' : String(processing)}
          meta={processingMeta(items)}
          loading={!restricted && initialLoading}
          tone={!restricted && processing > 0 ? 'accent' : 'default'}
        />
        <StatPane
          label="Storage"
          value={restricted ? '—' : formatBytes(storage)}
          meta="in this view"
          loading={!restricted && initialLoading}
        />
      </section>

      {restricted ? (
        <section className="mt-4 rounded-card border border-dashed border-line-strong bg-surface px-6 py-14 text-center shadow-card">
          <LockKeyhole aria-hidden="true" className="mx-auto text-ink-faint" size={26} />
          <h2 className="mt-3 text-sm font-semibold text-ink">Documents are members-only</h2>
          <p className="mx-auto mt-1.5 max-w-sm text-sm leading-6 text-ink-muted">
            Ask a workspace owner for viewer, editor or owner access. A platform admin role
            alone does not grant document access.
          </p>
        </section>
      ) : (
        <>
          {activeStageTotal > 0 ? (
            <section
              className="mt-3 overflow-hidden rounded-card border border-line bg-surface shadow-card"
              aria-label="Pipeline"
            >
              <PaneHead label="Active pipeline">
                <span className="font-mono text-[0.65rem] text-ink-faint">
                  {queueDepth} queued
                </span>
              </PaneHead>
              <div className="grid grid-cols-2 gap-x-6 gap-y-4 px-4 py-4 sm:grid-cols-4 sm:px-5">
                <PipelineStage
                  label="Queued"
                  count={stageCounts.queued}
                  share={total > 0 ? stageCounts.queued / total : 0}
                  tone={liveStage === 'queued' ? 'urgent' : 'idle'}
                />
                <PipelineStage
                  label="Fetching"
                  count={stageCounts.fetching}
                  share={total > 0 ? stageCounts.fetching / total : 0}
                  tone={liveStage === 'fetching' ? 'urgent' : 'idle'}
                />
                <PipelineStage
                  label="Extracting"
                  count={stageCounts.extracting}
                  share={total > 0 ? stageCounts.extracting / total : 0}
                  tone={liveStage === 'extracting' ? 'urgent' : 'idle'}
                />
                <PipelineStage
                  label="Ready"
                  count={ready}
                  share={total > 0 ? ready / total : 0}
                  tone="go"
                />
              </div>
            </section>
          ) : null}

          <div className="mt-3 grid gap-3 xl:grid-cols-2 xl:items-start">
            <section
              className="overflow-hidden rounded-card border border-line bg-surface shadow-card"
              aria-label="Recent runs"
            >
              <PaneHead label="Recent runs">
                <span className="font-mono text-[0.65rem] text-ink-faint">{runsMeta}</span>
              </PaneHead>
              {runsToday.error !== null ? (
                <div className="flex items-center justify-between gap-3 px-4 py-4 text-xs text-danger">
                  <span>Could not load pipeline runs: {runsToday.error}</span>
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm shrink-0"
                    onClick={runsToday.reload}
                  >
                    Retry
                  </button>
                </div>
              ) : workspaceRuns.length === 0 ? (
                <p className="px-4 py-8 text-center text-sm leading-6 text-ink-muted">
                  No runs yet. Upload a document and the pipeline will report here.
                </p>
              ) : (
                <div className="max-h-72 overflow-y-auto">
                  <table className="table">
                    <thead>
                      <tr>
                        <th scope="col">Document</th>
                        <th scope="col">State</th>
                        <th scope="col">Took</th>
                      </tr>
                    </thead>
                    <tbody>
                      {workspaceRuns.map((run: ProcessingRun) => {
                        const label =
                          run.filename ?? `Document ${run.document_id.slice(0, 8)}`
                        return (
                          <tr
                            key={run.id}
                            className={onOpenDocument !== undefined ? 'cursor-pointer' : undefined}
                            onClick={
                              onOpenDocument !== undefined
                                ? () => onOpenDocument(run.document_id)
                                : undefined
                            }
                          >
                            <td className="max-w-[18rem]">
                              <div className="flex items-center gap-2.5">
                                <span
                                  aria-hidden="true"
                                  className={`h-1.5 w-1.5 shrink-0 rounded-full ${runDotClass(run.status)}`}
                                />
                                {onOpenDocument !== undefined ? (
                                  <button
                                    type="button"
                                    className="block truncate text-left text-sm font-medium text-ink underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                                    onClick={(event) => {
                                      event.stopPropagation()
                                      onOpenDocument(run.document_id)
                                    }}
                                  >
                                    {label}
                                  </button>
                                ) : (
                                  <span className="block truncate text-sm font-medium text-ink">
                                    {label}
                                  </span>
                                )}
                              </div>
                            </td>
                            <td>
                              <span
                                className={`stamp whitespace-nowrap ${runStateChip(run.status)}`}
                              >
                                {runStatusLabel(run.status)}
                              </span>
                            </td>
                            <td className="whitespace-nowrap font-mono text-meta text-ink-muted">
                              {formatDuration(run.started_at, run.completed_at) ?? '—'}
                            </td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            <section
              className="overflow-hidden rounded-card border border-line bg-surface shadow-card"
              aria-label="Recently answered"
            >
              <PaneHead label="Recently answered">
                <button
                  type="button"
                  className="inline-flex items-center gap-1 text-xs font-medium text-ink-muted transition-colors hover:text-ink"
                  onClick={onOpenChat}
                >
                  Open chat
                  <ArrowRight aria-hidden="true" size={13} strokeWidth={1.65} />
                </button>
              </PaneHead>
              {questions.length === 0 ? (
                <p className="px-4 py-8 text-center text-sm leading-6 text-ink-muted">
                  No questions yet. Answers you get in the chat are listed here.
                </p>
              ) : (
                <table className="table">
                  <thead>
                    <tr>
                      <th scope="col">Question</th>
                      <th scope="col">When</th>
                    </tr>
                  </thead>
                  <tbody>
                    {questions.map((entry) => (
                      <tr
                        key={entry.id}
                        className={onResumeConversation !== undefined ? 'cursor-pointer' : undefined}
                        onClick={
                          onResumeConversation !== undefined
                            ? () => onResumeConversation(entry.id)
                            : undefined
                        }
                      >
                        <td className="max-w-[22rem]">
                          {onResumeConversation !== undefined ? (
                            <button
                              type="button"
                              className="block w-full truncate text-left text-sm font-medium text-ink underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                              onClick={(event) => {
                                event.stopPropagation()
                                onResumeConversation(entry.id)
                              }}
                            >
                              {entry.question}
                            </button>
                          ) : (
                            <span className="block truncate text-sm font-medium text-ink">
                              {entry.question}
                            </span>
                          )}
                        </td>
                        <td className="whitespace-nowrap font-mono text-meta text-ink-muted">
                          {entry.when}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
              <p className="border-t border-line px-5 py-2.5 text-xs text-ink-faint">
                Across workspaces · kept in this browser — the server stores no questions
              </p>
            </section>
          </div>
        </>
      )}
    </div>
  )
}

function PipelineStage({
  label,
  count,
  share,
  tone,
}: {
  label: string
  count: number
  share: number
  tone: 'go' | 'urgent' | 'idle'
}) {
  return (
    <div className="min-w-0">
      <p className={`eyebrow ${tone === 'urgent' ? 'text-accent-ink' : ''}`}>{label}</p>
      <p
        className={`mt-1 font-mono text-lg font-semibold leading-6 ${tone === 'urgent' ? 'text-accent-ink' : 'text-ink'}`}
      >
        {count}
      </p>
      <div className="mt-2">
        <TickBar share={share} tone={tone} />
      </div>
    </div>
  )
}

function processingMeta(items: Array<{ status: string }>): string {
  const extracting = items.filter((d) =>
    ['extracting', 'describing', 'storing_artifact', 'chunking', 'embedding', 'syncing'].includes(
      d.status,
    ),
  ).length
  const queued = items.filter((d) => d.status === 'queued').length
  const fetching = items.filter((d) =>
    ['fetching', 'awaiting_parser', 'processing'].includes(d.status),
  ).length
  const parts: string[] = []
  if (extracting > 0) parts.push(`${extracting} extracting`)
  if (fetching > 0) parts.push(`${fetching} fetching`)
  if (queued > 0) parts.push(`${queued} queued`)
  return parts.length > 0 ? parts.join(' · ') : 'idle'
}

export function EmptyWorkspace({ onCreate }: { onCreate?: () => void }) {
  return (
    <div className="mx-auto flex min-h-[60svh] max-w-lg flex-col items-center justify-center px-5 text-center">
      <span className="flex h-11 w-11 items-center justify-center rounded-card border border-line bg-surface text-ink-muted shadow-card">
        <Sparkles aria-hidden="true" size={20} />
      </span>
      <h1 className="mt-4 text-xl font-semibold tracking-[-0.02em] text-ink">No workspaces yet</h1>
      <p className="mt-2 text-sm leading-6 text-ink-muted">
        A workspace is the boundary for documents, context and membership. Create the first one to
        start uploading.
      </p>
      {onCreate === undefined ? null : (
        <button type="button" className="btn btn-primary mt-5" onClick={onCreate}>
          <Plus aria-hidden="true" size={16} />
          New workspace
        </button>
      )}
    </div>
  )
}
