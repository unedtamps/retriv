import { Fragment, useEffect, useMemo, useRef, useState } from 'react'
import {
  ArrowDown,
  ArrowUp,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  CornerDownRight,
  Eye,
  FileText,
  GitBranch,
  RotateCcw,
  Trash2,
} from 'lucide-react'
import type { ProcessingRuns } from '../hooks/useProcessingRuns'
import type { DocumentUpload, ProcessingRun, VersionRelationKind } from '../types'
import type { DocumentSortKey } from '../lib/documentGrouping'
import { findGroupIdForDocument, groupDocumentsByVersion } from '../lib/documentGrouping'
import {
  docCategoryLabel,
  documentStatusLabel,
  documentStatusTone,
  documentType,
  formatBytes,
  formatShortDate,
  isActiveStatus,
  isFailedStatus,
  runStatusLabel,
  STATUS_TONE_CLASSES,
  versionSignalBadge,
} from '../lib/visuals'

interface DocumentTableProps {
  documents: DocumentUpload[]
  total: number
  loading: boolean
  error: string | null
  canDelete: boolean
  canReindex?: boolean
  reindexingId?: string | null
  onReindex?: (document: DocumentUpload) => void
  canView?: boolean
  onView?: (document: DocumentUpload) => void
  onInspectVersions?: (document: DocumentUpload) => void
  runs?: ProcessingRuns
  focusDocumentId?: string | null
  hasActiveFilters?: boolean
  onClearFilters?: () => void
  onDelete: (document: DocumentUpload) => void
}

function failureHint(status: string): string | null {
  if (status === 'unsupported_format') return 'Unsupported file format'
  if (status === 'failed') return 'Extraction failed'
  if (status === 'cancelled') return 'Run cancelled'
  return null
}

export function DocumentTable({
  documents,
  total,
  loading,
  error,
  canDelete,
  canReindex = false,
  reindexingId = null,
  onReindex,
  canView = false,
  onView,
  onInspectVersions,
  runs,
  focusDocumentId,
  hasActiveFilters = false,
  onClearFilters,
  onDelete,
}: DocumentTableProps) {
  const tableRef = useRef<HTMLTableElement>(null)
  const [sortKey, setSortKey] = useState<DocumentSortKey | null>(null)
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('asc')
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(() => new Set())
  const [dismissedFocusDocId, setDismissedFocusDocId] = useState<string | null>(null)

  const activeRunByDocument = new Map<string, ProcessingRun>()
  if (runs !== undefined) {
    for (const run of runs.runs) {
      if (run.job_kind === 'delete') continue
      if (activeRunByDocument.has(run.document_id)) continue
      activeRunByDocument.set(run.document_id, run)
    }
  }

  const displayGroups = useMemo(
    () => groupDocumentsByVersion(documents, sortKey, sortDir),
    [documents, sortKey, sortDir],
  )

  // When something deep-links to an older version, keep its group open so the
  // focused row is rendered and the scroll/highlight effect can find it.
  const focusedGroupKey = useMemo(() => {
    if (focusDocumentId === null || focusDocumentId === undefined) return null
    const groupId = findGroupIdForDocument(displayGroups, focusDocumentId)
    if (groupId === null) return null
    const match = displayGroups.find(
      (entry) => entry.key === groupId || entry.groupId === groupId,
    )
    return match?.key ?? groupId
  }, [displayGroups, focusDocumentId])

  function toggleGroup(key: string, currentlyExpanded: boolean) {
    setExpandedGroups((current) => {
      const next = new Set(current)
      if (currentlyExpanded) next.delete(key)
      else next.add(key)
      return next
    })
    if (currentlyExpanded && focusedGroupKey === key && focusDocumentId) {
      setDismissedFocusDocId(focusDocumentId)
    }
  }

  function toggleSort(next: DocumentSortKey) {
    if (sortKey === next) {
      setSortDir((current) => (current === 'asc' ? 'desc' : 'asc'))
    } else {
      setSortKey(next)
      setSortDir(next === 'updated' || next === 'size' ? 'desc' : 'asc')
    }
  }

  function sortIcon(key: DocumentSortKey) {
    if (sortKey !== key) return null
    return sortDir === 'asc' ? (
      <ArrowUp aria-hidden="true" size={11} className="inline-block" />
    ) : (
      <ArrowDown aria-hidden="true" size={11} className="inline-block" />
    )
  }

  useEffect(() => {
    if (focusDocumentId === null || focusDocumentId === undefined) return
    const row = tableRef.current?.querySelector<HTMLElement>(
      `[data-document-id="${focusDocumentId}"]`,
    )
    if (row === null || row === undefined) return
    row.scrollIntoView?.({ block: 'center', behavior: 'smooth' })
    row.classList.add('document-focus')
    const timer = window.setTimeout(() => row.classList.remove('document-focus'), 2000)
    return () => {
      window.clearTimeout(timer)
      row.classList.remove('document-focus')
    }
  }, [focusDocumentId, documents.length, focusedGroupKey])

  return (
    <div className="overflow-hidden rounded-card border border-line bg-surface shadow-card">
      {error === null ? null : (
        <p className="border-b border-line px-5 py-3 text-sm text-danger" role="alert">
          {error}
        </p>
      )}

      {loading && documents.length === 0 ? (
        <div className="space-y-2 p-4" aria-label="Loading documents">
          {Array.from({ length: 4 }, (_, index) => (
            <div key={index} className="h-14 animate-pulse rounded-card bg-sunken" />
          ))}
        </div>
      ) : documents.length === 0 ? (
        <div className="flex flex-col items-center px-5 py-12 text-center">
          <FileText aria-hidden="true" className="text-ink-faint" size={24} />
          <p className="mt-3 text-sm font-medium text-ink">
            {total === 0 ? 'No documents in this workspace yet' : 'No documents match'}
          </p>
          <p className="mt-1 max-w-sm text-sm leading-6 text-ink-muted">
            {total === 0
              ? 'Upload a PDF, DOCX, CSV or JSON to make its content available to this workspace.'
              : 'Try a different filter to find the file you need.'}
          </p>
          {total > 0 && hasActiveFilters && onClearFilters !== undefined ? (
            <button
              type="button"
              className="btn btn-secondary btn-sm mt-4"
              onClick={onClearFilters}
            >
              Clear filters
            </button>
          ) : null}
        </div>
      ) : (
        <div className="relative overflow-x-auto">
          <table ref={tableRef} className="w-full min-w-[40rem] border-collapse text-left">
            <caption className="sr-only">Documents</caption>
            <thead>
              <tr className="border-b border-line text-left">
                <th className="px-4 py-3 text-xs font-medium text-ink-muted sm:px-5">
                  <button
                    type="button"
                    className="inline-flex items-center gap-1 hover:text-ink"
                    onClick={() => toggleSort('name')}
                  >
                    Name {sortIcon('name')}
                  </button>
                </th>
                <th className="hidden px-3 py-3 text-xs font-medium text-ink-muted sm:table-cell">
                  Type
                </th>
                <th className="hidden px-3 py-3 text-xs font-medium text-ink-muted md:table-cell">
                  <button
                    type="button"
                    className="inline-flex items-center gap-1 hover:text-ink"
                    onClick={() => toggleSort('size')}
                  >
                    Size {sortIcon('size')}
                  </button>
                </th>
                <th className="hidden px-3 py-3 text-xs font-medium text-ink-muted md:table-cell">
                  <button
                    type="button"
                    className="inline-flex items-center gap-1 hover:text-ink"
                    onClick={() => toggleSort('updated')}
                  >
                    Updated {sortIcon('updated')}
                  </button>
                </th>
                <th className="px-3 py-3 text-xs font-medium text-ink-muted">
                  <button
                    type="button"
                    className="inline-flex items-center gap-1 hover:text-ink"
                    onClick={() => toggleSort('state')}
                  >
                    State {sortIcon('state')}
                  </button>
                </th>
                <th className="w-12 px-4 py-3 sm:px-5">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {displayGroups.map((group) => {
                const olderCount = group.olderVersions.length
                const isAutoExpanded =
                  focusedGroupKey === group.key && dismissedFocusDocId !== focusDocumentId
                const isExpanded = expandedGroups.has(group.key) || isAutoExpanded

                return (
                  <Fragment key={group.key}>
                    <DocumentRow
                      document={group.primary}
                      variant="primary"
                      relationKind={group.relationKind}
                      activeRun={activeRunByDocument.get(group.primary.id)}
                      olderCount={olderCount}
                      hasActiveOrFailedChild={group.hasActiveOrFailedChild}
                      childPendingSuggestions={group.childPendingSuggestions}
                      isExpanded={isExpanded}
                      onToggle={
                        olderCount > 0 ? () => toggleGroup(group.key, isExpanded) : undefined
                      }
                      canView={canView}
                      onView={onView}
                      onInspectVersions={onInspectVersions}
                      canReindex={canReindex}
                      reindexingId={reindexingId}
                      onReindex={onReindex}
                      canDelete={canDelete}
                      onDelete={onDelete}
                    />
                    {isExpanded
                      ? group.olderVersions.map((child, childIndex) => (
                          <DocumentRow
                            key={child.id}
                            document={child}
                            variant="child"
                            isLastChild={childIndex === group.olderVersions.length - 1}
                            relationKind={group.relationKind}
                            activeRun={activeRunByDocument.get(child.id)}
                            canView={canView}
                            onView={onView}
                            onInspectVersions={onInspectVersions}
                            canReindex={canReindex}
                            reindexingId={reindexingId}
                            onReindex={onReindex}
                            canDelete={canDelete}
                            onDelete={onDelete}
                          />
                        ))
                      : null}
                  </Fragment>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}

interface DocumentRowProps {
  document: DocumentUpload
  variant: 'primary' | 'child'
  isLastChild?: boolean
  relationKind: VersionRelationKind | null
  activeRun: ProcessingRun | undefined
  olderCount?: number
  hasActiveOrFailedChild?: boolean
  childPendingSuggestions?: number
  isExpanded?: boolean
  onToggle?: () => void
  canView: boolean
  onView?: (document: DocumentUpload) => void
  onInspectVersions?: (document: DocumentUpload) => void
  canReindex: boolean
  reindexingId: string | null
  onReindex?: (document: DocumentUpload) => void
  canDelete: boolean
  onDelete: (document: DocumentUpload) => void
}

function DocumentRow({
  document,
  variant,
  isLastChild = false,
  relationKind,
  activeRun,
  olderCount = 0,
  hasActiveOrFailedChild = false,
  childPendingSuggestions = 0,
  isExpanded = false,
  onToggle,
  canView,
  onView,
  onInspectVersions,
  canReindex,
  reindexingId,
  onReindex,
  canDelete,
  onDelete,
}: DocumentRowProps) {
  const type = documentType(document.original_filename, document.detected_media_type)
  const progress =
    activeRun !== undefined && activeRun.chunk_count > 0
      ? `${activeRun.embedded_chunk_count}/${activeRun.chunk_count}`
      : null
  const profile = document.profile ?? null
  const entityName = profile?.primary_entities[0]?.name ?? null
  const categoryName =
    profile !== null ? docCategoryLabel(profile.doc_category, profile.doc_subtype) : ''
  const metadataParts = [entityName, categoryName || null, profile?.period_label ?? null].filter(
    (part): part is string => Boolean(part),
  )
  const version = document.version ?? null
  const versionBadge = version !== null ? versionSignalBadge(version) : null
  const pendingSuggestions = document.pending_version_suggestions ?? 0
  const isDeleting = document.status === 'deleting'
  const isFailed = isFailedStatus(document.status)
  const failText = failureHint(document.status)

  const isChild = variant === 'child'
  const isSuperseded = isChild && version?.is_superseded === true
  const isExpandable = !isChild && olderCount > 0 && onToggle !== undefined

  const olderLabel =
    relationKind === 'periodic_series'
      ? olderCount === 1
        ? '1 earlier period'
        : `${olderCount} earlier periods`
      : `${olderCount} superseded`

  const toggleLabel = isExpanded
    ? `Hide ${olderCount} older ${olderCount === 1 ? 'version' : 'versions'} of ${document.original_filename}`
    : `Show ${olderCount} older ${olderCount === 1 ? 'version' : 'versions'} of ${document.original_filename}`

  return (
    <tr
      data-document-id={document.id}
      className={
        isChild
          ? `group ${isLastChild ? 'border-b border-line' : 'border-b border-line/50'} bg-sunken/35 transition-colors last:border-b-0 hover:bg-sunken/70`
          : `group ${isExpanded ? 'border-b border-line/50' : 'border-b border-line'} transition-colors last:border-b-0 hover:bg-sunken/60`
      }
    >
      <td
        className={
          isChild ? 'px-4 py-2.5 align-middle sm:px-5' : 'px-4 py-3 align-middle sm:px-5'
        }
      >
        <div className={isChild ? 'relative min-w-0 pl-8' : 'min-w-0'}>
          {isChild ? (
            <>
              <span
                aria-hidden="true"
                className={`absolute left-2.5 top-[-0.65rem] w-px bg-line ${
                  isLastChild ? 'h-3.5' : 'bottom-[-0.65rem]'
                }`}
              />
              <CornerDownRight
                aria-hidden="true"
                size={13}
                className="absolute left-2.5 top-0.5 text-ink-faint"
              />
            </>
          ) : null}
          <div className="flex min-w-0 items-start gap-1.5">
            {isExpandable ? (
              <button
                type="button"
                className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded text-ink-faint transition-colors hover:bg-[var(--color-nav-hover)] hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-accent"
                aria-expanded={isExpanded}
                aria-label={toggleLabel}
                title={toggleLabel}
                onClick={onToggle}
              >
                {isExpanded ? (
                  <ChevronDown aria-hidden="true" size={14} />
                ) : (
                  <ChevronRight aria-hidden="true" size={14} />
                )}
              </button>
            ) : null}
            <div className="min-w-0">
              {canView && onView !== undefined ? (
                <button
                  type="button"
                  title={`${document.original_filename} (${document.id.slice(0, 8)})`}
                  className={
                    isSuperseded
                      ? 'block max-w-md truncate text-left text-sm font-medium text-ink-muted underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:text-ink-faint disabled:no-underline lg:max-w-lg'
                      : isChild
                        ? 'block max-w-md truncate text-left text-sm font-medium text-ink underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:text-ink-faint disabled:no-underline lg:max-w-lg'
                        : 'block max-w-md truncate text-left text-sm font-semibold text-ink underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:text-ink-faint disabled:no-underline lg:max-w-lg'
                  }
                  aria-label={`View ${document.original_filename}`}
                  disabled={isDeleting}
                  onClick={() => onView(document)}
                >
                  {document.original_filename}
                </button>
              ) : (
                <p
                  title={`${document.original_filename} (${document.id.slice(0, 8)})`}
                  className={
                    isSuperseded
                      ? 'max-w-md truncate text-sm font-medium text-ink-muted lg:max-w-lg'
                      : isChild
                        ? 'max-w-md truncate text-sm font-medium text-ink lg:max-w-lg'
                        : 'max-w-md truncate text-sm font-semibold text-ink lg:max-w-lg'
                  }
                >
                  {document.original_filename}
                </p>
              )}
              {metadataParts.length > 0 ? (
                <p className="mt-0.5 max-w-md truncate text-xs text-ink-muted lg:max-w-lg">
                  {metadataParts.join(' · ')}
                </p>
              ) : null}
              {versionBadge !== null ||
              pendingSuggestions > 0 ||
              document.row_count > 0 ||
              isExpandable ? (
                <div className="mt-1 flex flex-wrap items-center gap-1.5">
                  {versionBadge !== null ? (
                    onInspectVersions !== undefined ? (
                      <button
                        type="button"
                        className={`stamp cursor-pointer whitespace-nowrap transition-opacity hover:opacity-85 ${STATUS_TONE_CLASSES[versionBadge.tone]}`}
                        title={
                          version?.is_superseded && version.latest_filename
                            ? `Superseded by ${version.latest_filename}`
                            : 'Inspect document version history'
                        }
                        onClick={() => onInspectVersions(document)}
                      >
                        {versionBadge.label}
                      </button>
                    ) : (
                      <span
                        className={`stamp whitespace-nowrap ${STATUS_TONE_CLASSES[versionBadge.tone]}`}
                      >
                        {versionBadge.label}
                      </span>
                    )
                  ) : null}
                  {pendingSuggestions > 0 ? (
                    onInspectVersions !== undefined ? (
                      <button
                        type="button"
                        className={`stamp cursor-pointer whitespace-nowrap transition-opacity hover:opacity-85 ${STATUS_TONE_CLASSES.info}`}
                        title="Review potential version matches"
                        onClick={() => onInspectVersions(document)}
                      >
                        {pendingSuggestions === 1
                          ? '1 match suggestion'
                          : `${pendingSuggestions} match suggestions`}
                      </button>
                    ) : (
                      <span
                        className={`stamp whitespace-nowrap ${STATUS_TONE_CLASSES.info}`}
                      >
                        {pendingSuggestions === 1
                          ? '1 match suggestion'
                          : `${pendingSuggestions} match suggestions`}
                      </span>
                    )
                  ) : null}
                  {isExpandable ? (
                    <button
                      type="button"
                      className="stamp cursor-pointer whitespace-nowrap text-ink-muted transition-colors hover:text-ink"
                      aria-expanded={isExpanded}
                      title={
                        !isExpanded && hasActiveOrFailedChild
                          ? 'An older version is processing or failed'
                          : toggleLabel
                      }
                      onClick={onToggle}
                    >
                      {olderLabel}
                      {isExpanded ? (
                        <ChevronUp aria-hidden="true" size={11} />
                      ) : (
                        <ChevronDown aria-hidden="true" size={11} />
                      )}
                      {!isExpanded && hasActiveOrFailedChild ? (
                        <span
                          aria-hidden="true"
                          className="h-1.5 w-1.5 rounded-full bg-accent"
                        />
                      ) : null}
                      {!isExpanded && childPendingSuggestions > 0 && pendingSuggestions === 0 ? (
                        <span
                          aria-hidden="true"
                          className="font-mono text-[0.625rem] text-ink-muted"
                        >
                          {childPendingSuggestions} pending
                        </span>
                      ) : null}
                    </button>
                  ) : null}
                  {document.row_count > 0 ? (
                    <span className="font-mono text-[0.65rem] text-ink-faint">
                      {document.row_count} rows
                    </span>
                  ) : null}
                </div>
              ) : null}
            </div>
          </div>
        </div>
      </td>
      <td className="hidden px-3 py-3 align-middle sm:table-cell">
        <span className="stamp">{type}</span>
      </td>
      <td className="hidden whitespace-nowrap px-3 py-3 font-mono text-meta text-ink-muted md:table-cell">
        {formatBytes(document.size_bytes)}
      </td>
      <td className="hidden whitespace-nowrap px-3 py-3 font-mono text-meta text-ink-muted md:table-cell">
        {formatShortDate(document.created_at)}
      </td>
      <td className="px-3 py-3 align-middle">
        <div className="flex flex-wrap items-center gap-1.5">
          <span
            className={`stamp whitespace-nowrap ${
              isFailed
                ? 'border-danger/40 bg-danger-soft text-danger'
                : activeRun !== undefined
                  ? STATUS_TONE_CLASSES.info
                  : STATUS_TONE_CLASSES[documentStatusTone(document.status)]
            }`}
          >
            {activeRun !== undefined
              ? runStatusLabel(activeRun.status)
              : documentStatusLabel(document.status)}
          </span>
          {isFailed && canReindex && onReindex !== undefined ? (
            <button
              type="button"
              className="inline-flex items-center gap-1 rounded-stamp border border-line bg-surface px-2 py-0.5 text-[0.6875rem] font-medium text-ink transition-colors hover:border-line-strong hover:bg-sunken disabled:opacity-40"
              disabled={reindexingId === document.id}
              onClick={() => onReindex(document)}
            >
              <RotateCcw aria-hidden="true" size={11} />
              Retry
            </button>
          ) : null}
        </div>
        {progress !== null ? (
          <p className="mt-1 font-mono text-[0.65rem] text-ink-muted">{progress}</p>
        ) : failText !== null ? (
          <p className="mt-1 text-[0.7rem] text-danger/90">{failText}</p>
        ) : null}
      </td>
      <td className="px-4 py-3.5 align-middle sm:px-5">
        <div className="flex items-center justify-end gap-0.5">
          {onInspectVersions !== undefined ? (
            <button
              type="button"
              className="relative flex h-8 w-8 items-center justify-center rounded-full border border-transparent text-ink-faint transition-colors hover:bg-[var(--color-nav-hover)] hover:text-ink disabled:opacity-40"
              aria-label={`Intelligence and versions for ${document.original_filename}`}
              title="Intelligence & versions"
              disabled={isDeleting}
              onClick={() => onInspectVersions(document)}
            >
              <GitBranch aria-hidden="true" size={16} strokeWidth={1.65} />
              {pendingSuggestions > 0 ? (
                <span
                  aria-hidden="true"
                  className="absolute right-1.5 top-1.5 h-1.5 w-1.5 rounded-full bg-accent"
                />
              ) : null}
            </button>
          ) : null}
          {canView && onView !== undefined ? (
            <button
              type="button"
              className="flex h-8 w-8 items-center justify-center rounded-full border border-transparent text-ink-faint transition-colors hover:bg-[var(--color-nav-hover)] hover:text-ink disabled:opacity-40"
              aria-label={`Preview ${document.original_filename}`}
              title="Preview document"
              disabled={isDeleting}
              onClick={() => onView(document)}
            >
              <Eye aria-hidden="true" size={16} strokeWidth={1.65} />
            </button>
          ) : null}
          {canReindex && onReindex !== undefined ? (
            <button
              type="button"
              className="flex h-8 w-8 items-center justify-center rounded-full border border-transparent text-ink-faint transition-colors hover:bg-[var(--color-nav-hover)] hover:text-ink disabled:opacity-40"
              aria-label={`Reindex ${document.original_filename}`}
              disabled={
                reindexingId === document.id ||
                isActiveStatus(document.status) ||
                isDeleting
              }
              title={
                isActiveStatus(document.status)
                  ? 'A run is already in progress'
                  : 'Re-run extraction with the current pipeline'
              }
              onClick={() => onReindex(document)}
            >
              <RotateCcw
                aria-hidden="true"
                size={16}
                strokeWidth={1.65}
                className={reindexingId === document.id ? 'animate-spin' : undefined}
              />
            </button>
          ) : null}
          {canDelete ? (
            <>
              <span className="mx-1 h-4 w-px bg-line" aria-hidden="true" />
              <button
                type="button"
                className="flex h-8 w-8 items-center justify-center rounded-full border border-transparent text-ink-faint transition-colors hover:bg-danger-soft hover:text-danger disabled:opacity-40"
                aria-label={`Delete ${document.original_filename}`}
                title="Delete document"
                disabled={isDeleting}
                onClick={() => onDelete(document)}
              >
                <Trash2 aria-hidden="true" size={16} strokeWidth={1.65} />
              </button>
            </>
          ) : null}
        </div>
      </td>
    </tr>
  )
}
