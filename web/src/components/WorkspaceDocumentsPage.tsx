import { useCallback, useDeferredValue, useEffect, useMemo, useState } from 'react'
import {
  Check,
  ChevronDown,
  ChevronUp,
  FileUp,
  GitBranch,
  LockKeyhole,
  Search,
  X,
} from 'lucide-react'
import { api, getErrorMessage, isUnauthorized } from '../api'
import type { ApiResource } from '../hooks/useApiResource'
import type { ProcessingRuns } from '../hooks/useProcessingRuns'
import type { WorkspaceDocumentsData } from '../hooks/useWorkspaceDocuments'
import {
  collectDocumentCategories,
  collectDocumentFileTypes,
  normalizeDocCategory,
  type CanvasDocumentTypeOption,
} from '../lib/documentCanvasLayout'
import {
  docCategoryLabel,
  documentType,
  isActiveStatus,
  isFailedStatus,
  isReadyStatus,
  STATUS_TONE_CLASSES,
} from '../lib/visuals'
import type {
  DocumentGraph,
  DocumentGraphNode,
  DocumentUpload,
  DocumentVersionSuggestion,
  Workspace,
} from '../types'
import { DocumentGraphView } from './DocumentGraphView'
import { DocumentVersionsDialog } from './DocumentVersionsDialog'
import { RefreshButton } from './ui/RefreshButton'

type StatusFilter = 'all' | 'ready' | 'active' | 'failed'

const EMPTY_DOCUMENTS: DocumentUpload[] = []

const STATUS_FILTER_LABELS: Record<Exclude<StatusFilter, 'all'>, string> = {
  ready: 'Ready',
  active: 'Processing',
  failed: 'Failed',
}

interface WorkspaceDocumentsPageProps {
  workspace: Workspace
  documents: ApiResource<WorkspaceDocumentsData>
  runs?: ProcessingRuns
  focusDocumentId?: string | null
  canReindex?: boolean
  reindexingId?: string | null
  onReindex?: (document: DocumentUpload) => void
  canView?: boolean
  onView?: (document: DocumentUpload) => void
  onOpenDocumentById?: (documentId: string) => void
  onUnauthorized?: () => void
  onNotice?: (message: string, tone?: 'success' | 'error') => void
  onUpload: () => void
  onDeleteDocument: (document: DocumentUpload) => void
}

function nodeFromDocument(item: DocumentUpload): DocumentGraphNode {
  const profile = item.profile ?? null
  const version = item.version ?? null
  return {
    document_id: item.id,
    filename: item.original_filename,
    title: profile?.title ?? null,
    doc_category: profile?.doc_category ?? '',
    doc_subtype: profile?.doc_subtype ?? null,
    period_label: profile?.period_label ?? null,
    effective_date: profile?.effective_date ?? null,
    status: item.status,
    primary_entity: profile?.primary_entities?.[0]?.name ?? null,
    version_group_id: version?.group_id ?? null,
    version_group_name: version?.group_name ?? null,
    version_relation_kind: version?.relation_kind ?? null,
    version_rank: version?.version_rank ?? null,
    version_count: version?.version_count ?? null,
    is_latest: version?.is_latest ?? null,
    is_superseded: version?.is_superseded ?? false,
  }
}

function resolveDocCategory(node: DocumentGraphNode, item: DocumentUpload | undefined): string {
  const category = item?.profile?.doc_category
  if (category !== undefined && category !== null && category.trim() !== '') return category
  return node.doc_category
}

function resolveCategoryLabel(
  key: string,
  options: readonly CanvasDocumentTypeOption[],
): string {
  const match = options.find((option) => option.key === key)
  if (match !== undefined) return match.label
  if (key === 'uncategorized') return 'Uncategorized'
  const label = docCategoryLabel(key).trim()
  return label === '' ? key.replaceAll('_', ' ') : label
}

function matchesNodeQuery(
  node: DocumentGraphNode,
  item: DocumentUpload | undefined,
  query: string,
): boolean {
  const profile = item?.profile ?? null
  const filename = (item?.original_filename ?? node.filename).toLowerCase()
  if (filename.includes(query)) return true
  const title = (profile?.title ?? node.title)?.toLowerCase()
  if (title !== undefined && title.includes(query)) return true
  const rawCategory = resolveDocCategory(node, item)
  if (rawCategory.toLowerCase().includes(query)) return true
  const subtype = (profile?.doc_subtype ?? node.doc_subtype)?.toLowerCase()
  if (subtype !== undefined && subtype.includes(query)) return true
  const categoryLabel = docCategoryLabel(
    rawCategory,
    profile?.doc_subtype ?? node.doc_subtype,
  ).toLowerCase()
  if (categoryLabel.includes(query)) return true
  const period = (profile?.period_label ?? node.period_label)?.toLowerCase()
  if (period !== undefined && period.includes(query)) return true
  const documentNumber = profile?.document_number?.toLowerCase()
  if (documentNumber !== undefined && documentNumber.includes(query)) return true
  if (node.primary_entity !== null && node.primary_entity.toLowerCase().includes(query)) {
    return true
  }
  if (
    profile?.primary_entities?.some((entity) => entity.name.toLowerCase().includes(query)) === true
  ) {
    return true
  }
  return false
}

export function WorkspaceDocumentsPage({
  workspace,
  documents,
  focusDocumentId,
  canReindex,
  reindexingId,
  onReindex,
  canView,
  onView,
  onOpenDocumentById,
  onUnauthorized,
  onNotice,
  onUpload,
  onDeleteDocument,
}: WorkspaceDocumentsPageProps) {
  const rawItems = documents.data?.items ?? EMPTY_DOCUMENTS
  const total = documents.data?.total ?? 0
  const restricted = workspace.membership_role === null

  const items = useMemo(() => {
    if (rawItems.length === 0) return rawItems
    // Guard against a brief stale render after switching workspaces: keep only
    // documents that belong to the newly selected workspace.
    const matching = rawItems.filter((item) => item.workspace_id === workspace.id)
    return matching.length > 0 ? matching : []
  }, [rawItems, workspace.id])

  const [categoryFilter, setCategoryFilter] = useState('all')
  const [fileTypeFilter, setFileTypeFilter] = useState('all')
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
  const [hideSuperseded, setHideSuperseded] = useState(false)
  const [nameFilter, setNameFilter] = useState('')
  const [loadedGraph, setLoadedGraph] = useState<DocumentGraph | null>(null)
  const [inspectDocumentId, setInspectDocumentId] = useState<string | null>(null)
  const [suggestions, setSuggestions] = useState<DocumentVersionSuggestion[]>([])
  const [suggestionsExpanded, setSuggestionsExpanded] = useState(false)
  const [suggestionsTick, setSuggestionsTick] = useState(0)
  const [graphRefreshTick, setGraphRefreshTick] = useState(0)
  const [busySuggestionId, setBusySuggestionId] = useState<string | null>(null)
  const deferredName = useDeferredValue(nameFilter.trim().toLowerCase())

  useEffect(() => {
    setCategoryFilter('all')
    setFileTypeFilter('all')
    setStatusFilter('all')
    setNameFilter('')
    setHideSuperseded(false)
    setLoadedGraph(null)
    setInspectDocumentId(null)
    setSuggestions([])
    setSuggestionsExpanded(false)
  }, [workspace.id])

  useEffect(() => {
    if (restricted) return
    const controller = new AbortController()
    api
      .listVersionSuggestions(workspace.id, { status: 'pending', signal: controller.signal })
      .then((result) => {
        setSuggestions(result.items)
      })
      .catch((caught: unknown) => {
        if (caught instanceof Error && caught.name === 'AbortError') return
        if (isUnauthorized(caught)) onUnauthorized?.()
      })
    return () => controller.abort()
  }, [workspace.id, restricted, documents.data, suggestionsTick, onUnauthorized])

  const visibleSuggestions = restricted ? [] : suggestions

  const itemsById = useMemo(() => new Map(items.map((item) => [item.id, item])), [items])

  const mediaTypeById = useMemo(
    () => new Map(items.map((item) => [item.id, item.detected_media_type])),
    [items],
  )

  const documentStatusById = useMemo<ReadonlyMap<string, string> | undefined>(() => {
    if (documents.data === null || documents.data.complete === false) return undefined
    // Stale list data from the previously selected workspace is not authoritative.
    if (rawItems.length > 0 && items.length === 0) return undefined
    return new Map(items.map((item) => [item.id, item.status]))
  }, [documents.data, rawItems.length, items])

  const documentRowCountById = useMemo<ReadonlyMap<string, number>>(
    () => new Map(items.map((item) => [item.id, item.row_count])),
    [items],
  )

  const effectiveNodes = useMemo<DocumentGraphNode[]>(() => {
    if (loadedGraph !== null && loadedGraph.workspace_id === workspace.id) {
      const seen = new Set<string>()
      const merged: DocumentGraphNode[] = []
      for (const node of loadedGraph.nodes) {
        // Drop cards removed from the document list (e.g. immediately after a delete)
        // while the graph payload is still catching up.
        if (documentStatusById !== undefined && !itemsById.has(node.document_id)) continue
        seen.add(node.document_id)
        merged.push(node)
      }
      for (const item of items) {
        if (seen.has(item.id)) continue
        merged.push(nodeFromDocument(item))
      }
      return merged
    }
    return items.map(nodeFromDocument)
  }, [loadedGraph, workspace.id, documentStatusById, itemsById, items])

  const categoryOptions = useMemo(
    () => collectDocumentCategories(effectiveNodes),
    [effectiveNodes],
  )
  const fileTypeOptions = useMemo(
    () => collectDocumentFileTypes(effectiveNodes, mediaTypeById),
    [effectiveNodes, mediaTypeById],
  )

  const visibleCategoryOptions = useMemo(() => {
    if (categoryFilter === 'all') return categoryOptions
    if (categoryOptions.some((option) => option.key === categoryFilter)) return categoryOptions
    return [
      ...categoryOptions,
      {
        key: categoryFilter,
        label: resolveCategoryLabel(categoryFilter, categoryOptions),
        count: 0,
      },
    ]
  }, [categoryOptions, categoryFilter])

  const visibleFileTypeOptions = useMemo(() => {
    if (fileTypeFilter === 'all') return fileTypeOptions
    if (fileTypeOptions.some((option) => option.key === fileTypeFilter)) return fileTypeOptions
    return [...fileTypeOptions, { key: fileTypeFilter, label: fileTypeFilter, count: 0 }]
  }, [fileTypeOptions, fileTypeFilter])

  const supersededCount = useMemo(
    () =>
      effectiveNodes.filter((node) => {
        const item = itemsById.get(node.document_id)
        return (item?.version?.is_superseded ?? node.is_superseded) === true
      }).length,
    [effectiveNodes, itemsById],
  )

  const hasActiveFilters =
    nameFilter.trim() !== '' ||
    categoryFilter !== 'all' ||
    fileTypeFilter !== 'all' ||
    statusFilter !== 'all' ||
    hideSuperseded

  const activeFilterParts: string[] = []
  if (categoryFilter !== 'all') {
    activeFilterParts.push(resolveCategoryLabel(categoryFilter, categoryOptions))
  }
  if (fileTypeFilter !== 'all') activeFilterParts.push(fileTypeFilter)
  if (statusFilter !== 'all') activeFilterParts.push(STATUS_FILTER_LABELS[statusFilter])
  if (hideSuperseded) activeFilterParts.push('Hide superseded')
  const trimmedNameFilter = nameFilter.trim()
  if (trimmedNameFilter !== '') activeFilterParts.push(trimmedNameFilter)
  const activeFilterLabel = hasActiveFilters ? activeFilterParts.join(' · ') : null

  function clearFilters() {
    setNameFilter('')
    setCategoryFilter('all')
    setFileTypeFilter('all')
    setStatusFilter('all')
    setHideSuperseded(false)
  }

  const filteredNodes = effectiveNodes.filter((node) => {
    const item = itemsById.get(node.document_id)
    if (categoryFilter !== 'all') {
      const category = resolveDocCategory(node, item)
      if (normalizeDocCategory(category) !== categoryFilter) return false
    }
    const filename = item?.original_filename ?? node.filename
    if (fileTypeFilter !== 'all') {
      const type = documentType(
        filename,
        mediaTypeById.get(node.document_id) ?? '',
      ).toUpperCase()
      if (type !== fileTypeFilter) return false
    }
    const isSuperseded = (item?.version?.is_superseded ?? node.is_superseded) === true
    if (hideSuperseded && isSuperseded) return false
    const status = item?.status ?? node.status
    if (statusFilter === 'ready' && !isReadyStatus(status)) return false
    if (statusFilter === 'active' && !isActiveStatus(status)) return false
    if (statusFilter === 'failed' && !isFailedStatus(status)) return false
    if (deferredName !== '' && !matchesNodeQuery(node, item, deferredName)) return false
    return true
  })
  const filteredIds = filteredNodes.map((node) => node.document_id)

  const inspectDocument =
    inspectDocumentId === null
      ? null
      : (items.find((item) => item.id === inspectDocumentId) ?? null)

  const handleGraphLoaded = useCallback((graph: DocumentGraph) => {
    setLoadedGraph(graph)
  }, [])

  async function handleQuickConfirm(suggestion: DocumentVersionSuggestion) {
    setBusySuggestionId(suggestion.id)
    try {
      await api.confirmVersionSuggestion(workspace.id, suggestion.id, {
        newer_document_id: suggestion.suggested_newer_document_id,
        relation_kind: suggestion.suggested_relation,
      })
      setSuggestions((prev) => prev.filter((item) => item.id !== suggestion.id))
      documents.reload()
      setSuggestionsTick((tick) => tick + 1)
      onNotice?.('Version link confirmed.')
    } catch (caught) {
      if (isUnauthorized(caught)) onUnauthorized?.()
      else onNotice?.(getErrorMessage(caught), 'error')
    } finally {
      setBusySuggestionId(null)
    }
  }

  async function handleQuickDismiss(suggestion: DocumentVersionSuggestion) {
    setBusySuggestionId(suggestion.id)
    try {
      await api.dismissVersionSuggestion(workspace.id, suggestion.id)
      setSuggestions((prev) => prev.filter((item) => item.id !== suggestion.id))
      documents.reload()
      setSuggestionsTick((tick) => tick + 1)
      onNotice?.('Version suggestion dismissed.')
    } catch (caught) {
      if (isUnauthorized(caught)) onUnauthorized?.()
      else onNotice?.(getErrorMessage(caught), 'error')
    } finally {
      setBusySuggestionId(null)
    }
  }

  function handleRefreshAll() {
    documents.reload()
    setSuggestionsTick((tick) => tick + 1)
    setGraphRefreshTick((tick) => tick + 1)
  }

  function handleCanvasChanged() {
    documents.reload()
    setSuggestionsTick((tick) => tick + 1)
  }

  return (
    <div className="mx-auto max-w-[92rem] px-4 py-6 sm:px-6 lg:px-8 lg:py-8">
      <header className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex min-w-0 items-center gap-2.5">
          <h1 className="text-xl font-semibold tracking-[-0.02em] text-ink">Documents</h1>
          <span className="stamp">
            {restricted ? total : `${filteredNodes.length} of ${total}`}
          </span>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          {restricted ? null : (
            <RefreshButton
              label="Refresh document status"
              loading={documents.loading}
              onRefresh={handleRefreshAll}
            />
          )}
          {workspace.can_upload ? (
            <button type="button" className="btn btn-primary shrink-0" onClick={onUpload}>
              <FileUp aria-hidden="true" size={16} strokeWidth={1.65} />
              Upload document
            </button>
          ) : null}
        </div>
      </header>

      {restricted ? (
        <section className="mt-6 rounded-card border border-dashed border-line-strong bg-surface px-6 py-14 text-center">
          <LockKeyhole aria-hidden="true" className="mx-auto text-ink-faint" size={26} />
          <h2 className="mt-3 text-sm font-semibold text-ink">Documents are members-only</h2>
          <p className="mx-auto mt-1.5 max-w-sm text-sm leading-6 text-ink-muted">
            Ask a workspace owner for access. A platform admin role alone is not enough.
          </p>
        </section>
      ) : (
        <>
          {visibleSuggestions.length > 0 ? (
            <section
              aria-label="Pending version suggestions"
              className="mt-5 rounded-card border border-line bg-surface px-4 py-3 shadow-card"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 items-center gap-2.5">
                  <GitBranch aria-hidden="true" size={15} className="shrink-0 text-blue" />
                  <p className="text-xs font-semibold text-ink">
                    {visibleSuggestions.length === 1
                      ? '1 potential version match detected'
                      : `${visibleSuggestions.length} potential version matches detected`}
                  </p>
                </div>
                <button
                  type="button"
                  className="btn btn-secondary h-7 shrink-0 px-2.5 text-xs"
                  aria-expanded={suggestionsExpanded}
                  onClick={() => setSuggestionsExpanded((open) => !open)}
                >
                  {suggestionsExpanded ? (
                    <>
                      <ChevronUp aria-hidden="true" size={13} />
                      Hide
                    </>
                  ) : (
                    <>
                      <ChevronDown aria-hidden="true" size={13} />
                      Review
                    </>
                  )}
                </button>
              </div>

              {suggestionsExpanded ? (
                <ul className="mt-3 divide-y divide-line border-t border-line pt-2">
                  {visibleSuggestions.map((suggestion) => {
                    const newerDoc =
                      suggestion.suggested_newer_document_id === suggestion.document_a.document_id
                        ? suggestion.document_a
                        : suggestion.document_b
                    const olderDoc =
                      newerDoc.document_id === suggestion.document_a.document_id
                        ? suggestion.document_b
                        : suggestion.document_a
                    const busy = busySuggestionId === suggestion.id
                    return (
                      <li
                        key={suggestion.id}
                        className="flex flex-col gap-2 py-2.5 sm:flex-row sm:items-center sm:justify-between"
                      >
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-1.5 text-xs">
                            <span className="truncate font-semibold text-ink">
                              {newerDoc.filename}
                            </span>
                            <span className="text-ink-faint">
                              {suggestion.suggested_relation === 'supersedes'
                                ? 'supersedes'
                                : 'series with'}
                            </span>
                            <span className="truncate font-medium text-ink-muted">
                              {olderDoc.filename}
                            </span>
                            <span className={`stamp ${STATUS_TONE_CLASSES.info}`}>
                              {Math.round(suggestion.confidence * 100)}%
                            </span>
                          </div>
                          {suggestion.reasons.length > 0 ? (
                            <p className="mt-0.5 text-[0.7rem] text-ink-muted">
                              {suggestion.reasons.join(' · ')}
                            </p>
                          ) : null}
                        </div>
                        <div className="flex shrink-0 items-center gap-1.5">
                          <button
                            type="button"
                            className="btn btn-secondary h-7 px-2.5 text-xs"
                            disabled={busy}
                            onClick={() => setInspectDocumentId(newerDoc.document_id)}
                          >
                            Details
                          </button>
                          {workspace.can_delete ? (
                            <>
                              <button
                                type="button"
                                className="btn btn-secondary h-7 px-2.5 text-xs"
                                disabled={busy}
                                onClick={() => void handleQuickDismiss(suggestion)}
                              >
                                <X aria-hidden="true" size={13} />
                                Dismiss
                              </button>
                              <button
                                type="button"
                                className="btn btn-primary h-7 px-2.5 text-xs"
                                disabled={busy}
                                onClick={() => void handleQuickConfirm(suggestion)}
                              >
                                <Check aria-hidden="true" size={13} />
                                Confirm
                              </button>
                            </>
                          ) : null}
                        </div>
                      </li>
                    )
                  })}
                </ul>
              ) : null}
            </section>
          ) : null}

          <div className="mt-5 flex flex-wrap items-center gap-2">
            <div className="relative min-w-[12rem] flex-1 sm:max-w-sm">
              <Search
                aria-hidden="true"
                className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-faint"
                size={15}
                strokeWidth={1.65}
              />
              <input
                type="search"
                className="field h-8 rounded-full bg-sunken py-0 pl-9 pr-3 text-xs hover:border-line-strong focus:bg-surface"
                placeholder="Filter by name, entity, type, or period"
                aria-label="Filter documents by name, entity, type, or period"
                value={nameFilter}
                onChange={(event) => setNameFilter(event.target.value)}
              />
            </div>
            <div className="ml-auto flex flex-wrap items-center gap-2">
              {supersededCount > 0 ? (
                <button
                  type="button"
                  className={hideSuperseded ? 'chip-active h-7 px-2.5' : 'chip h-7 px-2.5'}
                  aria-pressed={hideSuperseded}
                  onClick={() => setHideSuperseded((current) => !current)}
                >
                  Hide superseded ({supersededCount})
                </button>
              ) : null}
              <select
                className="field h-8 w-auto rounded-full py-0 pl-3 pr-7 text-xs font-medium text-ink-muted"
                aria-label="Filter by status"
                value={statusFilter}
                onChange={(event) => setStatusFilter(event.target.value as StatusFilter)}
              >
                <option value="all">Status: all</option>
                <option value="ready">Status: ready</option>
                <option value="active">Status: processing</option>
                <option value="failed">Status: failed</option>
              </select>
              {hasActiveFilters ? (
                <button
                  type="button"
                  className="btn btn-secondary h-8 px-3 text-xs"
                  onClick={clearFilters}
                >
                  Clear filters
                </button>
              ) : null}
            </div>
          </div>

          <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-2">
            <div
              className="flex flex-wrap items-center gap-1.5"
              role="group"
              aria-label="Filter by document type"
            >
              <button
                type="button"
                className={categoryFilter === 'all' ? 'chip-active' : 'chip'}
                aria-pressed={categoryFilter === 'all'}
                onClick={() => setCategoryFilter('all')}
              >
                All
                <span className="font-mono text-[10px] opacity-70">{effectiveNodes.length}</span>
              </button>
              {visibleCategoryOptions.map((option) => (
                <button
                  key={option.key}
                  type="button"
                  className={categoryFilter === option.key ? 'chip-active' : 'chip'}
                  aria-pressed={categoryFilter === option.key}
                  onClick={() => setCategoryFilter(option.key)}
                >
                  {option.label}
                  <span className="font-mono text-[10px] opacity-70">{option.count}</span>
                </button>
              ))}
            </div>

            {visibleFileTypeOptions.length > 1 || fileTypeFilter !== 'all' ? (
              <>
                <span aria-hidden="true" className="h-5 w-px shrink-0 bg-line" />
                <div
                  className="flex flex-wrap items-center gap-1.5"
                  role="group"
                  aria-label="Filter by file format"
                >
                  <button
                    type="button"
                    className={fileTypeFilter === 'all' ? 'chip-active' : 'chip'}
                    aria-pressed={fileTypeFilter === 'all'}
                    onClick={() => setFileTypeFilter('all')}
                  >
                    All formats
                  </button>
                  {visibleFileTypeOptions.map((option) => (
                    <button
                      key={option.key}
                      type="button"
                      className={fileTypeFilter === option.key ? 'chip-active' : 'chip'}
                      aria-pressed={fileTypeFilter === option.key}
                      onClick={() => setFileTypeFilter(option.key)}
                    >
                      {option.label}
                      <span className="font-mono text-[10px] opacity-70">{option.count}</span>
                    </button>
                  ))}
                </div>
              </>
            ) : null}
          </div>

          <div className="mt-3">
            <DocumentGraphView
              key={workspace.id}
              workspace={workspace}
              refreshKey={graphRefreshTick}
              filteredDocumentIds={filteredIds}
              hasActiveFilters={hasActiveFilters}
              activeFilterLabel={activeFilterLabel}
              documentStatusById={documentStatusById}
              documentRowCountById={documentRowCountById}
              focusDocumentId={focusDocumentId}
              canManage={workspace.can_delete}
              canView={Boolean(canView)}
              canReindex={Boolean(canReindex)}
              reindexingId={reindexingId}
              onClearFilters={clearFilters}
              onGraphLoaded={handleGraphLoaded}
              onPreview={(documentId) => {
                const target = items.find((item) => item.id === documentId)
                if (target !== undefined && onView !== undefined) {
                  onView(target)
                  return
                }
                onOpenDocumentById?.(documentId)
              }}
              onInspectVersions={(documentId) => setInspectDocumentId(documentId)}
              onReindex={(documentId) => {
                const target = items.find((item) => item.id === documentId)
                if (target !== undefined) onReindex?.(target)
              }}
              onDeleteDocument={(documentId) => {
                const target = items.find((item) => item.id === documentId)
                if (target !== undefined) onDeleteDocument(target)
              }}
              onChanged={handleCanvasChanged}
              onUnauthorized={onUnauthorized}
              onNotice={onNotice}
            />
          </div>
        </>
      )}

      {inspectDocument !== null ? (
        <DocumentVersionsDialog
          workspace={workspace}
          document={inspectDocument}
          workspaceDocuments={items}
          canManage={workspace.can_delete}
          canView={Boolean(canView)}
          onOpenDocument={(documentId) => {
            setInspectDocumentId(null)
            onOpenDocumentById?.(documentId)
          }}
          onChanged={handleRefreshAll}
          onUnauthorized={onUnauthorized ?? (() => {})}
          onNotice={onNotice ?? (() => {})}
          onClose={() => setInspectDocumentId(null)}
        />
      ) : null}
    </div>
  )
}
