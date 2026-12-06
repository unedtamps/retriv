import { useEffect, useMemo, useRef, useState } from 'react'
import { ArrowDown, ArrowUp, Eye, FileText, GitBranch, RotateCcw, Trash2 } from 'lucide-react'
import type { ProcessingRuns } from '../hooks/useProcessingRuns'
import type { DocumentUpload, ProcessingRun } from '../types'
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

type SortKey = 'name' | 'size' | 'updated' | 'state'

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
  const [sortKey, setSortKey] = useState<SortKey | null>(null)
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('asc')

  const activeRunByDocument = new Map<string, ProcessingRun>()
  if (runs !== undefined) {
    for (const run of runs.runs) {
      if (run.job_kind === 'delete') continue
      if (activeRunByDocument.has(run.document_id)) continue
      activeRunByDocument.set(run.document_id, run)
    }
  }

  const sortedDocuments = useMemo(() => {
    if (sortKey === null) return documents
    const list = [...documents]
    const dir = sortDir === 'asc' ? 1 : -1
    list.sort((left, right) => {
      switch (sortKey) {
        case 'name':
          return left.original_filename.localeCompare(right.original_filename) * dir
        case 'size':
          return (left.size_bytes - right.size_bytes) * dir
        case 'updated':
          return left.created_at.localeCompare(right.created_at) * dir
        case 'state':
          return left.status.localeCompare(right.status) * dir
      }
    })
    return list
  }, [documents, sortKey, sortDir])

  function toggleSort(next: SortKey) {
    if (sortKey === next) {
      setSortDir((current) => (current === 'asc' ? 'desc' : 'asc'))
    } else {
      setSortKey(next)
      setSortDir(next === 'updated' || next === 'size' ? 'desc' : 'asc')
    }
  }

  function sortIcon(key: SortKey) {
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
    row.scrollIntoView({ block: 'center', behavior: 'smooth' })
    row.classList.add('document-focus')
    const timer = window.setTimeout(() => row.classList.remove('document-focus'), 2000)
    return () => {
      window.clearTimeout(timer)
      row.classList.remove('document-focus')
    }
  }, [focusDocumentId, documents.length])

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
              <tr className="border-b border-line-strong text-left">
                <th className="px-4 py-2.5 text-[0.6875rem] font-semibold uppercase tracking-[0.06em] text-ink-muted sm:px-5">
                  <button
                    type="button"
                    className="inline-flex items-center gap-1 hover:text-ink"
                    onClick={() => toggleSort('name')}
                  >
                    Name {sortIcon('name')}
                  </button>
                </th>
                <th className="hidden px-3 py-2.5 text-[0.6875rem] font-semibold uppercase tracking-[0.06em] text-ink-muted sm:table-cell">
                  Type
                </th>
                <th className="hidden px-3 py-2.5 text-[0.6875rem] font-semibold uppercase tracking-[0.06em] text-ink-muted md:table-cell">
                  <button
                    type="button"
                    className="inline-flex items-center gap-1 hover:text-ink"
                    onClick={() => toggleSort('size')}
                  >
                    Size {sortIcon('size')}
                  </button>
                </th>
                <th className="hidden px-3 py-2.5 text-[0.6875rem] font-semibold uppercase tracking-[0.06em] text-ink-muted md:table-cell">
                  <button
                    type="button"
                    className="inline-flex items-center gap-1 hover:text-ink"
                    onClick={() => toggleSort('updated')}
                  >
                    Updated {sortIcon('updated')}
                  </button>
                </th>
                <th className="px-3 py-2.5 text-[0.6875rem] font-semibold uppercase tracking-[0.06em] text-ink-muted">
                  <button
                    type="button"
                    className="inline-flex items-center gap-1 hover:text-ink"
                    onClick={() => toggleSort('state')}
                  >
                    State {sortIcon('state')}
                  </button>
                </th>
                <th className="w-12 px-4 py-2.5 sm:px-5">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {sortedDocuments.map((document) => {
                const type = documentType(document.original_filename, document.detected_media_type)
                const activeRun = activeRunByDocument.get(document.id)
                const progress =
                  activeRun !== undefined && activeRun.chunk_count > 0
                    ? `${activeRun.embedded_chunk_count}/${activeRun.chunk_count}`
                    : null
                const profile = document.profile ?? null
                const entityName = profile?.primary_entities[0]?.name ?? null
                const categoryName =
                  profile !== null
                    ? docCategoryLabel(profile.doc_category, profile.doc_subtype)
                    : ''
                const metadataParts = [
                  entityName,
                  categoryName || null,
                  profile?.period_label ?? null,
                ].filter((part): part is string => Boolean(part))
                const version = document.version ?? null
                const versionBadge = version !== null ? versionSignalBadge(version) : null
                const pendingSuggestions = document.pending_version_suggestions ?? 0
                const isDeleting = document.status === 'deleting'
                const isFailed = isFailedStatus(document.status)
                const failText = failureHint(document.status)

                return (
                  <tr
                    key={document.id}
                    data-document-id={document.id}
                    className="group border-b border-line transition-colors last:border-b-0 hover:bg-sunken/60"
                  >
                    <td className="px-4 py-3 align-middle sm:px-5">
                      <div className="min-w-0">
                        {canView && onView !== undefined ? (
                          <button
                            type="button"
                            title={`${document.original_filename} (${document.id.slice(0, 8)})`}
                            className="block max-w-md truncate text-left text-sm font-semibold text-ink underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:text-ink-faint disabled:no-underline lg:max-w-lg"
                            aria-label={`View ${document.original_filename}`}
                            disabled={isDeleting}
                            onClick={() => onView(document)}
                          >
                            {document.original_filename}
                          </button>
                        ) : (
                          <p
                            title={`${document.original_filename} (${document.id.slice(0, 8)})`}
                            className="max-w-md truncate text-sm font-semibold text-ink lg:max-w-lg"
                          >
                            {document.original_filename}
                          </p>
                        )}
                        {metadataParts.length > 0 ? (
                          <p className="mt-0.5 max-w-md truncate text-xs text-ink-muted lg:max-w-lg">
                            {metadataParts.join(' · ')}
                          </p>
                        ) : null}
                        {versionBadge !== null || pendingSuggestions > 0 || document.row_count > 0 ? (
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
                            {document.row_count > 0 ? (
                              <span className="font-mono text-[0.65rem] text-ink-faint">
                                {document.row_count} rows
                              </span>
                            ) : null}
                          </div>
                        ) : null}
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
                    <td className="px-4 py-3 align-middle sm:px-5">
                      <div className="flex items-center justify-end gap-1">
                        {onInspectVersions !== undefined ? (
                          <button
                            type="button"
                            className="relative flex h-8 w-8 items-center justify-center rounded-control border border-transparent text-ink-faint transition-colors hover:border-line hover:bg-surface hover:text-ink disabled:opacity-40"
                            aria-label={`Intelligence and versions for ${document.original_filename}`}
                            title="Intelligence & versions"
                            disabled={isDeleting}
                            onClick={() => onInspectVersions(document)}
                          >
                            <GitBranch aria-hidden="true" size={15} />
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
                            className="flex h-8 w-8 items-center justify-center rounded-control border border-transparent text-ink-faint transition-colors hover:border-line hover:bg-surface hover:text-ink disabled:opacity-40"
                            aria-label={`Preview ${document.original_filename}`}
                            title="Preview document"
                            disabled={isDeleting}
                            onClick={() => onView(document)}
                          >
                            <Eye aria-hidden="true" size={15} />
                          </button>
                        ) : null}
                        {canReindex && onReindex !== undefined ? (
                          <button
                            type="button"
                            className="flex h-8 w-8 items-center justify-center rounded-control border border-transparent text-ink-faint transition-colors hover:border-line hover:bg-surface hover:text-ink disabled:opacity-40"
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
                              size={15}
                              className={reindexingId === document.id ? 'animate-spin' : undefined}
                            />
                          </button>
                        ) : null}
                        {canDelete ? (
                          <>
                            <span className="mx-1 h-4 w-px bg-line" aria-hidden="true" />
                            <button
                              type="button"
                              className="flex h-8 w-8 items-center justify-center rounded-control border border-transparent text-ink-faint transition-colors hover:border-danger/30 hover:bg-danger-soft hover:text-danger disabled:opacity-40"
                              aria-label={`Delete ${document.original_filename}`}
                              title="Delete document"
                              disabled={isDeleting}
                              onClick={() => onDelete(document)}
                            >
                              <Trash2 aria-hidden="true" size={15} />
                            </button>
                          </>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
