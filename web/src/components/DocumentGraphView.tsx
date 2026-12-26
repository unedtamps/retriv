import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type {
  KeyboardEvent as ReactKeyboardEvent,
  PointerEvent as ReactPointerEvent,
  WheelEvent as ReactWheelEvent,
} from 'react'
import {
  ArrowLeftRight,
  ArrowUpRight,
  Check,
  Eye,
  GitBranch,
  LayoutGrid,
  Link2,
  Maximize,
  Minus,
  MousePointer2,
  Plus,
  Search,
  Trash2,
  Unlink,
  X,
} from 'lucide-react'
import { api, getErrorMessage, isUnauthorized } from '../api'
import {
  CARD_HEIGHT,
  CARD_WIDTH,
  clearSavedCanvasPositions,
  computeArrowGeometry,
  computeBoundsFromPositions,
  computeCanvasLayout,
  computeDraftArrowGeometry,
  computeDynamicGroupFrames,
  computeFitCamera,
  hitTestCard,
  loadSavedCanvasPositions,
  mergeWithSavedPositions,
  saveCanvasPositions,
  screenToCanvas,
  type CanvasCamera,
  type CanvasPoint,
  type PortSide,
} from '../lib/documentCanvasLayout'
import { docCategoryLabel } from '../lib/visuals'
import type {
  DocumentGraph,
  DocumentGraphEdge,
  DocumentGraphEdgeKind,
  DocumentGraphNode,
  DocumentRelationType,
  Workspace,
} from '../types'
import { FileTypeIcon } from './FileTypeIcon'

interface DocumentGraphViewProps {
  workspace: Workspace
  /** Incremented by the parent when external mutations (e.g. Versions dialog, Refresh) occur. */
  refreshKey?: number
  /** Document ids currently visible in the List tab, used to dim filtered-out cards. */
  filteredDocumentIds?: string[]
  hasActiveFilters?: boolean
  canManage: boolean
  canView?: boolean
  onPreview?: (documentId: string) => void
  onInspectVersions?: (documentId: string) => void
  onChanged?: () => void
  onUnauthorized?: () => void
  onNotice?: (message: string, tone?: 'success' | 'error') => void
}

type CanvasTool = 'select' | 'arrow'

type LinkKind =
  | 'supersedes'
  | 'periodic_series'
  | 'amends'
  | 'references'
  | 'exhibits'
  | 'renews'

interface InlineConnectDraft {
  sourceId: string
  targetId: string
  kind: LinkKind
  note: string
}

interface LiveArrowDrag {
  sourceId: string
  sourceSide: PortSide | null
  pointerWorld: CanvasPoint
  snapTargetId: string | null
  /** True when initiated in Arrow tool mode (commits immediately on drop). */
  instantCommit: boolean
}

const ZOOM_MIN = 0.25
const ZOOM_MAX = 2.4

const EDGE_FILTER_KINDS: Array<{ kind: DocumentGraphEdgeKind; label: string; dotColor: string }> = [
  { kind: 'version_supersedes', label: 'Supersedes', dotColor: 'var(--color-accent)' },
  { kind: 'version_periodic_series', label: 'Series', dotColor: 'var(--color-teal)' },
  { kind: 'relation', label: 'Relations', dotColor: '#6366f1' },
  { kind: 'suggestion', label: 'Suggestions', dotColor: 'var(--color-amber)' },
]

const CONNECT_OPTIONS: Array<{
  kind: LinkKind
  label: string
  shortLabel: string
  hint: string
  color: string
  shortcut: string
}> = [
  {
    kind: 'supersedes',
    label: 'Supersedes',
    shortLabel: 'Supersedes',
    hint: 'Replaces an older version',
    color: 'var(--color-accent)',
    shortcut: '1',
  },
  {
    kind: 'periodic_series',
    label: 'Periodic series',
    shortLabel: 'Series',
    hint: 'Chronological series (e.g. Q1 → Q2)',
    color: 'var(--color-teal)',
    shortcut: '2',
  },
  {
    kind: 'amends',
    label: 'Amends',
    shortLabel: 'Amends',
    hint: 'Modifies an earlier document',
    color: '#6366f1',
    shortcut: '3',
  },
  {
    kind: 'references',
    label: 'References',
    shortLabel: 'References',
    hint: 'Cites another document',
    color: 'var(--color-ink-muted)',
    shortcut: '4',
  },
  {
    kind: 'exhibits',
    label: 'Exhibit of',
    shortLabel: 'Exhibit',
    hint: 'Attached to a parent document',
    color: 'var(--color-coral)',
    shortcut: '5',
  },
  {
    kind: 'renews',
    label: 'Renews',
    shortLabel: 'Renews',
    hint: 'Extends a prior document',
    color: 'var(--color-success)',
    shortcut: '6',
  },
]

const RELATION_TYPE_BY_KIND: Record<
  'amends' | 'references' | 'exhibits' | 'renews',
  DocumentRelationType
> = {
  amends: 'AMENDS',
  references: 'REFERENCES',
  exhibits: 'EXHIBITS_OF',
  renews: 'RENEWS',
}

const RELATION_LABELS: Record<string, string> = {
  AMENDS: 'Amends',
  REFERENCES: 'References',
  SUPERSEDES: 'Supersedes',
  EXHIBITS_OF: 'Exhibit of',
  RENEWS: 'Renews',
}

const PORT_SIDES: PortSide[] = ['top', 'right', 'bottom', 'left']

function clampZoom(zoom: number): number {
  return Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, zoom))
}

function connectOptionFor(kind: LinkKind) {
  return CONNECT_OPTIONS.find((item) => item.kind === kind) ?? CONNECT_OPTIONS[0]
}

function edgeTypeLabel(edge: DocumentGraphEdge): string {
  switch (edge.kind) {
    case 'version_supersedes':
      return edge.relation_type === 'periodic_series' ? 'Series' : 'Supersedes'
    case 'version_periodic_series':
      return 'Series'
    case 'suggestion': {
      const pct = edge.confidence !== null ? ` · ${Math.round(edge.confidence * 100)}%` : ''
      return `${edge.suggested_relation === 'periodic_series' ? 'Suggested series' : 'Suggested supersedes'}${pct}`
    }
    default:
      return RELATION_LABELS[edge.relation_type] ?? edge.relation_type
  }
}

function edgeStrokeColor(edge: DocumentGraphEdge): string {
  switch (edge.kind) {
    case 'version_supersedes':
      return 'var(--color-accent)'
    case 'version_periodic_series':
      return 'var(--color-teal)'
    case 'suggestion':
      return 'var(--color-amber)'
    default: {
      switch (edge.relation_type) {
        case 'AMENDS':
          return '#6366f1'
        case 'EXHIBITS_OF':
          return 'var(--color-coral)'
        case 'RENEWS':
          return 'var(--color-success)'
        case 'SUPERSEDES':
          return 'var(--color-accent)'
        default:
          return 'var(--color-ink-muted)'
      }
    }
  }
}

function versionBadge(node: DocumentGraphNode): string | null {
  if (
    node.version_rank === null ||
    node.version_count === null ||
    node.version_relation_kind === null
  ) {
    return null
  }
  const prefix = node.version_relation_kind === 'periodic_series' ? '#' : 'v'
  const suffix = node.is_latest === true ? ' · latest' : node.is_superseded ? ' · superseded' : ''
  return `${prefix}${node.version_rank}/${node.version_count}${suffix}`
}

function portPositionClass(side: PortSide): string {
  switch (side) {
    case 'top':
      return '-top-1.5 left-1/2 -translate-x-1/2'
    case 'right':
      return '-right-1.5 top-1/2 -translate-y-1/2'
    case 'bottom':
      return '-bottom-1.5 left-1/2 -translate-x-1/2'
    case 'left':
      return '-left-1.5 top-1/2 -translate-y-1/2'
  }
}

export function DocumentGraphView({
  workspace,
  refreshKey = 0,
  filteredDocumentIds,
  hasActiveFilters = false,
  canManage,
  canView = false,
  onPreview,
  onInspectVersions,
  onChanged,
  onUnauthorized,
  onNotice,
}: DocumentGraphViewProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const searchInputRef = useRef<HTMLInputElement>(null)
  const didFitRef = useRef(false)
  const positionsRef = useRef<Record<string, CanvasPoint>>({})
  const cameraRef = useRef<CanvasCamera>({ x: 0, y: 0, zoom: 1 })
  const panDragRef = useRef<{
    pointerId: number
    startX: number
    startY: number
    originX: number
    originY: number
  } | null>(null)
  const cardDragRef = useRef<{
    pointerId: number
    nodeId: string
    offsetX: number
    offsetY: number
    startClientX: number
    startClientY: number
    moved: boolean
  } | null>(null)
  const arrowDragRef = useRef<{
    pointerId: number
    sourceId: string
    sourceSide: PortSide | null
    instantCommit: boolean
  } | null>(null)
  const spacePressedRef = useRef(false)

  const [graph, setGraph] = useState<DocumentGraph | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [positions, setPositions] = useState<Record<string, CanvasPoint>>({})
  const [standaloneHeaderY, setStandaloneHeaderY] = useState<number | null>(null)
  const [camera, setCamera] = useState<CanvasCamera>({ x: 0, y: 0, zoom: 1 })
  const [tool, setTool] = useState<CanvasTool>('select')
  const [activeConnectKind, setActiveConnectKind] = useState<LinkKind>('supersedes')
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null)
  const [selectedEdgeId, setSelectedEdgeId] = useState<string | null>(null)
  const [hoveredNodeId, setHoveredNodeId] = useState<string | null>(null)
  const [hoveredEdgeId, setHoveredEdgeId] = useState<string | null>(null)
  const [liveArrow, setLiveArrow] = useState<LiveArrowDrag | null>(null)
  const [inlineDraft, setInlineDraft] = useState<InlineConnectDraft | null>(null)
  const [suggestionRelationOverride, setSuggestionRelationOverride] = useState<
    'supersedes' | 'periodic_series' | null
  >(null)
  const [suggestionSwapped, setSuggestionSwapped] = useState(false)
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)
  const [activeKinds, setActiveKinds] = useState<Record<DocumentGraphEdgeKind, boolean>>({
    version_supersedes: true,
    version_periodic_series: true,
    relation: true,
    suggestion: true,
  })
  const [searchQuery, setSearchQuery] = useState('')
  const [searchOpen, setSearchOpen] = useState(false)
  const [reloadTick, setReloadTick] = useState(0)
  const [isPanning, setIsPanning] = useState(false)

  const onUnauthorizedRef = useRef(onUnauthorized)

  useEffect(() => {
    positionsRef.current = positions
    cameraRef.current = camera
    onUnauthorizedRef.current = onUnauthorized
  }, [positions, camera, onUnauthorized])

  const fitBounds = useCallback(
    (nextPositions: Record<string, CanvasPoint>, nextNodes: readonly DocumentGraphNode[]) => {
      const container = containerRef.current
      const width = container?.clientWidth || 960
      const height = container?.clientHeight || 580
      const nextFrames = computeDynamicGroupFrames(nextNodes, nextPositions)
      const bounds = computeBoundsFromPositions(nextPositions, nextFrames)
      const nextCam = computeFitCamera(bounds, width, height)
      cameraRef.current = nextCam
      setCamera(nextCam)
    },
    [],
  )

  const applyGraphData = useCallback(
    (data: DocumentGraph, preserveCurrentPositions: boolean) => {
      const computed = computeCanvasLayout(data.nodes, data.edges)
      const saved = loadSavedCanvasPositions(workspace.id)
      const baseOverrides = preserveCurrentPositions
        ? { ...saved, ...positionsRef.current }
        : saved
      const nextPositions = mergeWithSavedPositions(computed.positions, baseOverrides)
      positionsRef.current = nextPositions
      setGraph(data)
      setPositions(nextPositions)
      setStandaloneHeaderY(
        Object.keys(saved).length === 0 ? computed.standaloneHeaderY : null,
      )
      if (!didFitRef.current && data.nodes.length > 0) {
        didFitRef.current = true
        fitBounds(nextPositions, data.nodes)
      }
    },
    [fitBounds, workspace.id],
  )

  useEffect(() => {
    const controller = new AbortController()
    let active = true
    const preservePositions = didFitRef.current
    api
      .getDocumentGraph(workspace.id, controller.signal)
      .then((data) => {
        if (!active) return
        applyGraphData(data, preservePositions)
        setError(null)
        setLoading(false)
      })
      .catch((caught: unknown) => {
        if (!active) return
        if (caught instanceof Error && caught.name === 'AbortError') return
        if (isUnauthorized(caught)) {
          onUnauthorizedRef.current?.()
        } else {
          setError(getErrorMessage(caught))
        }
        setLoading(false)
      })
    return () => {
      active = false
      controller.abort()
    }
  }, [workspace.id, reloadTick, refreshKey, applyGraphData])

  const refreshGraph = useCallback(async () => {
    const data = await api.getDocumentGraph(workspace.id)
    applyGraphData(data, true)
    return data
  }, [applyGraphData, workspace.id])

  const graphNodes = useMemo(() => graph?.nodes ?? [], [graph])
  const allEdges = useMemo(() => graph?.edges ?? [], [graph])

  const nodeById = useMemo(() => {
    const map = new Map<string, DocumentGraphNode>()
    for (const node of graphNodes) map.set(node.document_id, node)
    return map
  }, [graphNodes])

  const frames = useMemo(
    () => computeDynamicGroupFrames(graphNodes, positions),
    [graphNodes, positions],
  )

  const visibleEdges = useMemo(
    () => allEdges.filter((edge) => activeKinds[edge.kind]),
    [allEdges, activeKinds],
  )

  const edgeCounts = useMemo(() => {
    const counts: Record<DocumentGraphEdgeKind, number> = {
      version_supersedes: 0,
      version_periodic_series: 0,
      relation: 0,
      suggestion: 0,
    }
    for (const edge of allEdges) counts[edge.kind] += 1
    return counts
  }, [allEdges])

  const selectedNode = selectedNodeId === null ? null : (nodeById.get(selectedNodeId) ?? null)
  const selectedEdge =
    selectedEdgeId === null
      ? null
      : (allEdges.find((edge) => edge.id === selectedEdgeId) ?? null)

  const searchTerm = searchQuery.trim().toLowerCase()
  const searchMatches = useMemo<DocumentGraphNode[]>(() => {
    if (searchTerm === '') return []
    return graphNodes.filter((node) =>
      [
        node.filename,
        node.title,
        node.primary_entity,
        node.doc_category,
        node.doc_subtype,
        node.period_label,
      ].some((value) => value !== null && value.toLowerCase().includes(searchTerm)),
    )
  }, [graphNodes, searchTerm])

  const highlightedIds = useMemo<ReadonlySet<string> | null>(() => {
    const searching = searchTerm !== ''
    const hasDraft = inlineDraft !== null
    if (
      !searching &&
      !hasActiveFilters &&
      selectedNodeId === null &&
      selectedEdgeId === null &&
      !hasDraft
    ) {
      return null
    }
    const set = new Set<string>()
    if (searching) {
      for (const node of searchMatches) set.add(node.document_id)
    } else if (hasActiveFilters) {
      for (const id of filteredDocumentIds ?? []) set.add(id)
    }
    if (selectedNodeId !== null) {
      set.add(selectedNodeId)
      for (const edge of allEdges) {
        if (edge.source_document_id === selectedNodeId) set.add(edge.target_document_id)
        if (edge.target_document_id === selectedNodeId) set.add(edge.source_document_id)
      }
    }
    if (selectedEdge !== null) {
      set.add(selectedEdge.id)
      set.add(selectedEdge.source_document_id)
      set.add(selectedEdge.target_document_id)
    }
    if (inlineDraft !== null) {
      set.add(inlineDraft.sourceId)
      if (inlineDraft.targetId !== '') set.add(inlineDraft.targetId)
    }
    return set
  }, [
    searchTerm,
    searchMatches,
    hasActiveFilters,
    filteredDocumentIds,
    selectedNodeId,
    selectedEdgeId,
    selectedEdge,
    inlineDraft,
    allEdges,
  ])

  const renderedArrows = useMemo(() => {
    // Group parallel edges between the same unordered pair so curves separate cleanly.
    const pairTotals = new Map<string, number>()
    const pairSeen = new Map<string, number>()
    for (const edge of visibleEdges) {
      const a = edge.source_document_id
      const b = edge.target_document_id
      const key = a < b ? `${a}|${b}` : `${b}|${a}`
      pairTotals.set(key, (pairTotals.get(key) ?? 0) + 1)
    }

    return visibleEdges
      .map((edge) => {
        const srcPos = positions[edge.source_document_id]
        const dstPos = positions[edge.target_document_id]
        if (srcPos === undefined || dstPos === undefined) return null
        const a = edge.source_document_id
        const b = edge.target_document_id
        const key = a < b ? `${a}|${b}` : `${b}|${a}`
        const slot = pairSeen.get(key) ?? 0
        pairSeen.set(key, slot + 1)
        const total = pairTotals.get(key) ?? 1
        const geom = computeArrowGeometry(
          { x: srcPos.x, y: srcPos.y, width: CARD_WIDTH, height: CARD_HEIGHT },
          { x: dstPos.x, y: dstPos.y, width: CARD_WIDTH, height: CARD_HEIGHT },
          slot,
          total,
        )
        return { edge, geom }
      })
      .filter((item): item is { edge: DocumentGraphEdge; geom: ReturnType<typeof computeArrowGeometry> } => item !== null)
  }, [visibleEdges, positions])

  const liveDraftArrow = useMemo(() => {
    if (liveArrow !== null) {
      const srcPos = positions[liveArrow.sourceId]
      if (srcPos === undefined) return null
      const snapPos =
        liveArrow.snapTargetId !== null ? positions[liveArrow.snapTargetId] : undefined
      return {
        geom: computeDraftArrowGeometry(
          { x: srcPos.x, y: srcPos.y, width: CARD_WIDTH, height: CARD_HEIGHT },
          liveArrow.pointerWorld,
          liveArrow.sourceSide,
          snapPos !== undefined
            ? { x: snapPos.x, y: snapPos.y, width: CARD_WIDTH, height: CARD_HEIGHT }
            : null,
        ),
        color: connectOptionFor(activeConnectKind).color,
        label: connectOptionFor(activeConnectKind).shortLabel,
      }
    }
    if (inlineDraft !== null && inlineDraft.targetId !== '') {
      const srcPos = positions[inlineDraft.sourceId]
      const dstPos = positions[inlineDraft.targetId]
      if (srcPos === undefined || dstPos === undefined) return null
      return {
        geom: computeArrowGeometry(
          { x: srcPos.x, y: srcPos.y, width: CARD_WIDTH, height: CARD_HEIGHT },
          { x: dstPos.x, y: dstPos.y, width: CARD_WIDTH, height: CARD_HEIGHT },
        ),
        color: connectOptionFor(inlineDraft.kind).color,
        label: connectOptionFor(inlineDraft.kind).shortLabel,
      }
    }
    return null
  }, [liveArrow, inlineDraft, positions, activeConnectKind])

  async function saveConnectionDirect(
    sourceId: string,
    targetId: string,
    kind: LinkKind,
    note = '',
  ) {
    if (sourceId === '' || targetId === '' || sourceId === targetId) return
    setBusy(true)
    setActionError(null)
    try {
      const cleanNote = note.trim()
      if (kind === 'supersedes' || kind === 'periodic_series') {
        await api.linkDocumentVersion(workspace.id, sourceId, {
          related_document_id: targetId,
          direction: 'newer',
          relation_kind: kind,
          ...(cleanNote === '' ? {} : { version_note: cleanNote }),
        })
      } else {
        await api.createDocumentRelation(workspace.id, {
          source_document_id: sourceId,
          target_document_id: targetId,
          relation_type: RELATION_TYPE_BY_KIND[kind],
          ...(cleanNote === '' ? {} : { evidence_note: cleanNote }),
        })
      }
      setInlineDraft(null)
      const updated = await refreshGraph()
      const created = updated.edges.find(
        (edge) =>
          (edge.source_document_id === sourceId && edge.target_document_id === targetId) ||
          (edge.source_document_id === targetId && edge.target_document_id === sourceId),
      )
      if (created !== undefined) {
        // Ensure the filter chip for the newly created arrow kind is enabled so it shows immediately.
        setActiveKinds((current) =>
          current[created.kind] ? current : { ...current, [created.kind]: true },
        )
        setSelectedNodeId(null)
        setSelectedEdgeId(created.id)
      }
      onChanged?.()
      onNotice?.(`Connected as ${connectOptionFor(kind).label}.`, 'success')
    } catch (caught) {
      if (isUnauthorized(caught)) {
        onUnauthorized?.()
      } else {
        setActionError(getErrorMessage(caught))
      }
    } finally {
      setBusy(false)
    }
  }

  async function runEdgeMutation(
    action: () => Promise<unknown>,
    successMessage: string,
    options?: { clearSelection?: boolean; optimisticRemoveEdgeId?: string },
  ) {
    const clearSelection = options?.clearSelection ?? true
    setBusy(true)
    setActionError(null)
    const previousGraph = graph
    if (options?.optimisticRemoveEdgeId !== undefined) {
      const removeId = options.optimisticRemoveEdgeId
      setGraph((current) =>
        current === null
          ? null
          : { ...current, edges: current.edges.filter((edge) => edge.id !== removeId) },
      )
    }
    try {
      await action()
      await refreshGraph()
      if (clearSelection) setSelectedEdgeId(null)
      onChanged?.()
      onNotice?.(successMessage, 'success')
    } catch (caught) {
      if (previousGraph !== null) setGraph(previousGraph)
      if (isUnauthorized(caught)) {
        onUnauthorized?.()
      } else {
        setActionError(getErrorMessage(caught))
      }
    } finally {
      setBusy(false)
    }
  }

  function handleUnlinkDocument(documentId: string) {
    void runEdgeMutation(
      () => api.unlinkDocumentVersion(workspace.id, documentId),
      'Document unlinked from version group.',
      { clearSelection: false },
    )
  }

  const handleDeleteOrUnlinkEdgeRef = useRef<(edge: DocumentGraphEdge) => void>(() => {})

  function handleDeleteOrUnlinkEdge(edge: DocumentGraphEdge) {
    if (edge.kind === 'relation' && edge.relation_id !== null) {
      const relationId = edge.relation_id
      void runEdgeMutation(
        () => api.deleteDocumentRelation(workspace.id, relationId),
        'Connection removed.',
        { optimisticRemoveEdgeId: edge.id },
      )
      return
    }
    if (edge.kind === 'version_supersedes' || edge.kind === 'version_periodic_series') {
      void runEdgeMutation(
        () => api.unlinkDocumentVersion(workspace.id, edge.source_document_id),
        'Version link removed.',
        { optimisticRemoveEdgeId: edge.id },
      )
    }
  }

  useEffect(() => {
    handleDeleteOrUnlinkEdgeRef.current = handleDeleteOrUnlinkEdge
  })

  function handleChangeGroupRelation(
    groupId: string,
    nextRelation: 'supersedes' | 'periodic_series',
  ) {
    void runEdgeMutation(
      () =>
        api.updateVersionGroup(workspace.id, groupId, {
          relation_kind: nextRelation,
        }),
      nextRelation === 'supersedes'
        ? 'Group switched to Supersedes.'
        : 'Group switched to Periodic series.',
      { clearSelection: false },
    )
  }

  function handleConfirmSuggestion(edge: DocumentGraphEdge) {
    if (edge.kind !== 'suggestion' || edge.suggestion_id === null) return
    const suggestionId = edge.suggestion_id
    const chosenRelation = suggestionRelationOverride ?? edge.suggested_relation ?? 'supersedes'
    const newerId = suggestionSwapped ? edge.target_document_id : edge.source_document_id
    void runEdgeMutation(
      () =>
        api.confirmVersionSuggestion(workspace.id, suggestionId, {
          newer_document_id: newerId,
          relation_kind: chosenRelation,
        }),
      'Version link confirmed.',
      { optimisticRemoveEdgeId: edge.id },
    )
  }

  function handleDismissSuggestion(edge: DocumentGraphEdge) {
    if (edge.kind !== 'suggestion' || edge.suggestion_id === null) return
    const suggestionId = edge.suggestion_id
    void runEdgeMutation(
      () => api.dismissVersionSuggestion(workspace.id, suggestionId),
      'Version suggestion dismissed.',
      { optimisticRemoveEdgeId: edge.id },
    )
  }

  function selectNode(nodeId: string | null) {
    setSelectedNodeId(nodeId)
    setSelectedEdgeId(null)
    setActionError(null)
  }

  function selectEdge(edgeId: string | null) {
    setSelectedEdgeId(edgeId)
    setSelectedNodeId(null)
    setInlineDraft(null)
    setSuggestionRelationOverride(null)
    setSuggestionSwapped(false)
    setActionError(null)
  }

  function openInlineConnect(sourceId: string, targetId: string | null, preferredKind?: LinkKind) {
    const candidates = graphNodes.filter((node) => node.document_id !== sourceId)
    let nextTarget = targetId ?? ''
    if (nextTarget === '') {
      const neighbor = allEdges.find(
        (edge) => edge.source_document_id === sourceId || edge.target_document_id === sourceId,
      )
      nextTarget =
        neighbor === undefined
          ? (candidates[0]?.document_id ?? '')
          : neighbor.source_document_id === sourceId
            ? neighbor.target_document_id
            : neighbor.source_document_id
    }
    setSelectedEdgeId(null)
    setSelectedNodeId(null)
    setActionError(null)
    setInlineDraft({
      sourceId,
      targetId: nextTarget,
      kind: preferredKind ?? activeConnectKind,
      note: '',
    })
  }

  function pickConnectionOptionOnCanvas(kind: LinkKind) {
    setActiveConnectKind(kind)
    setTool('arrow')
    if (inlineDraft !== null) {
      setInlineDraft((current) => (current === null ? null : { ...current, kind }))
    }
  }

  function focusNode(documentId: string) {
    const pos = positionsRef.current[documentId]
    const container = containerRef.current
    if (pos !== undefined && container !== null) {
      const zoom = Math.max(cameraRef.current.zoom, 0.95)
      const cx = pos.x + CARD_WIDTH * 0.5
      const cy = pos.y + CARD_HEIGHT * 0.5
      const nextCam: CanvasCamera = {
        x: container.clientWidth * 0.5 - cx * zoom,
        y: container.clientHeight * 0.5 - cy * zoom,
        zoom,
      }
      cameraRef.current = nextCam
      setCamera(nextCam)
    }
    selectNode(documentId)
    setSearchQuery('')
    setSearchOpen(false)
  }

  function handleSearchKeyDown(event: ReactKeyboardEvent<HTMLInputElement>) {
    if (event.key === 'Escape') {
      setSearchQuery('')
      setSearchOpen(false)
      event.currentTarget.blur()
      return
    }
    if (event.key === 'Enter' && searchMatches.length > 0) {
      event.preventDefault()
      focusNode(searchMatches[0].document_id)
    }
  }

  function zoomBy(factor: number) {
    const container = containerRef.current
    const cx = (container?.clientWidth ?? 960) * 0.5
    const cy = (container?.clientHeight ?? 580) * 0.5
    setCamera((current) => {
      const nextZoom = clampZoom(current.zoom * factor)
      const ratio = nextZoom / current.zoom
      const nextCam: CanvasCamera = {
        x: cx - (cx - current.x) * ratio,
        y: cy - (cy - current.y) * ratio,
        zoom: nextZoom,
      }
      cameraRef.current = nextCam
      return nextCam
    })
  }

  function handleFitView() {
    fitBounds(positionsRef.current, graphNodes)
  }

  function handleTidyLayout() {
    if (graph === null) return
    clearSavedCanvasPositions(workspace.id)
    const computed = computeCanvasLayout(graph.nodes, graph.edges)
    positionsRef.current = computed.positions
    setPositions(computed.positions)
    setStandaloneHeaderY(computed.standaloneHeaderY)
    fitBounds(computed.positions, graph.nodes)
  }

  // Excalidraw-like keyboard shortcuts (V, A, 1-6, Space pan, Escape, Delete).
  useEffect(() => {
    function isTypingTarget(target: EventTarget | null): boolean {
      if (!(target instanceof HTMLElement)) return false
      const tag = target.tagName
      return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable
    }

    function onKeyDown(event: KeyboardEvent) {
      if (isTypingTarget(event.target)) return
      if (event.key === ' ') {
        spacePressedRef.current = true
        return
      }
      if (event.key === 'Escape') {
        setLiveArrow(null)
        arrowDragRef.current = null
        setInlineDraft(null)
        setSelectedNodeId(null)
        setSelectedEdgeId(null)
        setTool('select')
        return
      }
      if (event.metaKey || event.ctrlKey || event.altKey) return
      const lower = event.key.toLowerCase()
      if (lower === 'v') {
        setTool('select')
        return
      }
      if (lower === 'a' && canManage) {
        setTool('arrow')
        return
      }
      if (canManage && event.key >= '1' && event.key <= '6') {
        const option = CONNECT_OPTIONS[Number(event.key) - 1]
        if (option !== undefined) {
          setActiveConnectKind(option.kind)
          setTool('arrow')
          setInlineDraft((current) =>
            current === null ? null : { ...current, kind: option.kind },
          )
        }
        return
      }
      if (
        (event.key === 'Delete' || event.key === 'Backspace') &&
        canManage &&
        selectedEdge !== null &&
        !busy &&
        selectedEdge.kind !== 'suggestion'
      ) {
        event.preventDefault()
        handleDeleteOrUnlinkEdgeRef.current(selectedEdge)
      }
    }

    function onKeyUp(event: KeyboardEvent) {
      if (event.key === ' ') {
        spacePressedRef.current = false
      }
    }

    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('keyup', onKeyUp)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('keyup', onKeyUp)
    }
  }, [canManage, selectedEdge, busy])

  function localPoint(clientX: number, clientY: number): CanvasPoint {
    const rect = containerRef.current?.getBoundingClientRect()
    if (rect === undefined) return { x: clientX, y: clientY }
    return { x: clientX - rect.left, y: clientY - rect.top }
  }

  function handleCanvasWheel(event: ReactWheelEvent<HTMLDivElement>) {
    // Allow smooth scrolling inside open dropdowns/lists without zooming canvas.
    if (event.target instanceof HTMLElement && event.target.closest('[data-canvas-ui="true"]')) {
      return
    }
    event.preventDefault()
    const local = localPoint(event.clientX, event.clientY)
    const factor = Math.exp(-event.deltaY * 0.0014)
    setCamera((current) => {
      const nextZoom = clampZoom(current.zoom * factor)
      const ratio = nextZoom / current.zoom
      const nextCam: CanvasCamera = {
        x: local.x - (local.x - current.x) * ratio,
        y: local.y - (local.y - current.y) * ratio,
        zoom: nextZoom,
      }
      cameraRef.current = nextCam
      return nextCam
    })
  }

  function handleCanvasPointerDown(event: ReactPointerEvent<HTMLDivElement>) {
    if (event.button !== 0 && event.button !== 1) return
    if (event.target instanceof HTMLElement && event.target.closest('[data-canvas-ui="true"]')) {
      return
    }
    // Start panning on empty canvas background.
    event.currentTarget.setPointerCapture?.(event.pointerId)
    panDragRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      originX: cameraRef.current.x,
      originY: cameraRef.current.y,
    }
    setIsPanning(true)
    if (event.button === 0) {
      setSelectedNodeId(null)
      setSelectedEdgeId(null)
    }
  }

  function handleCardPointerDown(
    event: ReactPointerEvent<HTMLDivElement>,
    nodeId: string,
  ) {
    if (event.button !== 0) return
    event.stopPropagation()
    if (spacePressedRef.current) {
      // Space-drag always pans the canvas.
      containerRef.current?.setPointerCapture?.(event.pointerId)
      panDragRef.current = {
        pointerId: event.pointerId,
        startX: event.clientX,
        startY: event.clientY,
        originX: cameraRef.current.x,
        originY: cameraRef.current.y,
      }
      setIsPanning(true)
      return
    }

    const container = containerRef.current
    container?.setPointerCapture?.(event.pointerId)
    const local = localPoint(event.clientX, event.clientY)
    const world = screenToCanvas(local.x, local.y, cameraRef.current)

    if ((tool === 'arrow' || event.shiftKey) && canManage) {
      arrowDragRef.current = {
        pointerId: event.pointerId,
        sourceId: nodeId,
        sourceSide: null,
        instantCommit: tool === 'arrow',
      }
      setLiveArrow({
        sourceId: nodeId,
        sourceSide: null,
        pointerWorld: world,
        snapTargetId: null,
        instantCommit: tool === 'arrow',
      })
      return
    }

    const pos = positionsRef.current[nodeId]
    if (pos === undefined) return
    cardDragRef.current = {
      pointerId: event.pointerId,
      nodeId,
      offsetX: world.x - pos.x,
      offsetY: world.y - pos.y,
      startClientX: event.clientX,
      startClientY: event.clientY,
      moved: false,
    }
  }

  function handlePortPointerDown(
    event: ReactPointerEvent<HTMLButtonElement>,
    nodeId: string,
    side: PortSide,
  ) {
    if (event.button !== 0 || !canManage) return
    event.stopPropagation()
    containerRef.current?.setPointerCapture?.(event.pointerId)
    const local = localPoint(event.clientX, event.clientY)
    const world = screenToCanvas(local.x, local.y, cameraRef.current)
    const instantCommit = tool === 'arrow'
    arrowDragRef.current = {
      pointerId: event.pointerId,
      sourceId: nodeId,
      sourceSide: side,
      instantCommit,
    }
    setLiveArrow({
      sourceId: nodeId,
      sourceSide: side,
      pointerWorld: world,
      snapTargetId: null,
      instantCommit,
    })
  }

  function handleCanvasPointerMove(event: ReactPointerEvent<HTMLDivElement>) {
    const pan = panDragRef.current
    if (pan !== null && pan.pointerId === event.pointerId) {
      const nextCam: CanvasCamera = {
        ...cameraRef.current,
        x: pan.originX + (event.clientX - pan.startX),
        y: pan.originY + (event.clientY - pan.startY),
      }
      cameraRef.current = nextCam
      setCamera(nextCam)
      return
    }

    const arrowDrag = arrowDragRef.current
    if (arrowDrag !== null && arrowDrag.pointerId === event.pointerId) {
      const local = localPoint(event.clientX, event.clientY)
      const world = screenToCanvas(local.x, local.y, cameraRef.current)
      const snapTargetId = hitTestCard(positionsRef.current, world.x, world.y, arrowDrag.sourceId, 16)
      setLiveArrow({
        sourceId: arrowDrag.sourceId,
        sourceSide: arrowDrag.sourceSide,
        pointerWorld: world,
        snapTargetId,
        instantCommit: arrowDrag.instantCommit,
      })
      return
    }

    const cardDrag = cardDragRef.current
    if (cardDrag !== null && cardDrag.pointerId === event.pointerId) {
      const dist = Math.hypot(
        event.clientX - cardDrag.startClientX,
        event.clientY - cardDrag.startClientY,
      )
      if (dist >= 4) cardDrag.moved = true
      if (!cardDrag.moved) return
      const local = localPoint(event.clientX, event.clientY)
      const world = screenToCanvas(local.x, local.y, cameraRef.current)
      const nextPoint: CanvasPoint = {
        x: Math.round(world.x - cardDrag.offsetX),
        y: Math.round(world.y - cardDrag.offsetY),
      }
      setPositions((current) => {
        const next = { ...current, [cardDrag.nodeId]: nextPoint }
        positionsRef.current = next
        return next
      })
    }
  }

  function handleCanvasPointerUp(event: ReactPointerEvent<HTMLDivElement>) {
    if (containerRef.current?.hasPointerCapture?.(event.pointerId)) {
      containerRef.current.releasePointerCapture(event.pointerId)
    }

    if (panDragRef.current !== null && panDragRef.current.pointerId === event.pointerId) {
      panDragRef.current = null
      setIsPanning(false)
      return
    }

    const arrowDrag = arrowDragRef.current
    if (arrowDrag !== null && arrowDrag.pointerId === event.pointerId) {
      arrowDragRef.current = null
      const local = localPoint(event.clientX, event.clientY)
      const world = screenToCanvas(local.x, local.y, cameraRef.current)
      const targetId = hitTestCard(positionsRef.current, world.x, world.y, arrowDrag.sourceId, 16)
      setLiveArrow(null)
      if (targetId !== null) {
        if (arrowDrag.instantCommit) {
          void saveConnectionDirect(arrowDrag.sourceId, targetId, activeConnectKind)
        } else {
          openInlineConnect(arrowDrag.sourceId, targetId)
        }
      }
      return
    }

    const cardDrag = cardDragRef.current
    if (cardDrag !== null && cardDrag.pointerId === event.pointerId) {
      cardDragRef.current = null
      if (cardDrag.moved) {
        saveCanvasPositions(workspace.id, positionsRef.current)
      } else {
        selectNode(cardDrag.nodeId)
      }
    }
  }

  function handleCanvasPointerCancel(event: ReactPointerEvent<HTMLDivElement>) {
    if (containerRef.current?.hasPointerCapture?.(event.pointerId)) {
      containerRef.current.releasePointerCapture(event.pointerId)
    }
    panDragRef.current = null
    cardDragRef.current = null
    arrowDragRef.current = null
    setIsPanning(false)
    setLiveArrow(null)
  }

  const searchVisible = searchOpen && searchTerm !== ''
  const selectedEdgeSource =
    selectedEdge === null ? null : (nodeById.get(selectedEdge.source_document_id) ?? null)
  const selectedEdgeTarget =
    selectedEdge === null ? null : (nodeById.get(selectedEdge.target_document_id) ?? null)
  const draftSource = inlineDraft === null ? null : (nodeById.get(inlineDraft.sourceId) ?? null)
  const draftTargetOptions =
    inlineDraft === null
      ? []
      : graphNodes.filter((node) => node.document_id !== inlineDraft.sourceId)
  const connectionsForSelectedNode =
    selectedNode === null
      ? []
      : allEdges.filter(
          (edge) =>
            edge.source_document_id === selectedNode.document_id ||
            edge.target_document_id === selectedNode.document_id,
        )

  // Dot-grid spacing scales smoothly with camera zoom like Excalidraw.
  const gridStep = Math.max(12, 24 * camera.zoom)
  const gridBgStyle = {
    backgroundImage:
      'radial-gradient(circle, var(--color-line-strong) 1px, transparent 1px)',
    backgroundSize: `${gridStep.toFixed(2)}px ${gridStep.toFixed(2)}px`,
    backgroundPosition: `${(camera.x % gridStep).toFixed(2)}px ${(camera.y % gridStep).toFixed(2)}px`,
  }

  const canvasCursorClass = isPanning
    ? 'cursor-grabbing'
    : tool === 'arrow'
      ? 'cursor-crosshair'
      : 'cursor-grab'

  return (
    <div
      ref={containerRef}
      role="region"
      aria-label="Document canvas"
      aria-busy={loading}
      className={`relative h-[min(74vh,720px)] min-h-[500px] w-full select-none overflow-hidden rounded-card border border-line bg-sunken ${canvasCursorClass}`}
      style={{ ...gridBgStyle, touchAction: 'none' }}
      onWheel={handleCanvasWheel}
      onPointerDown={handleCanvasPointerDown}
      onPointerMove={handleCanvasPointerMove}
      onPointerUp={handleCanvasPointerUp}
      onPointerCancel={handleCanvasPointerCancel}
    >
      {/* GPU-accelerated World Stage */}
      <div
        className="pointer-events-none absolute left-0 top-0 origin-top-left will-change-transform"
        style={{
          transform: `translate3d(${camera.x}px, ${camera.y}px, 0) scale(${camera.zoom})`,
        }}
      >
        {/* 1. Version Group Frames */}
        {frames.map((frame) => {
          const isSeries = frame.relationKind === 'periodic_series'
          return (
            <div
              key={frame.groupId}
              className="pointer-events-none absolute rounded-2xl border border-dashed border-line-strong/80 bg-surface/40"
              style={{
                left: frame.x,
                top: frame.y,
                width: frame.width,
                height: frame.height,
              }}
            >
              <div className="pointer-events-auto flex items-center gap-2 px-3.5 py-2">
                <span className="max-w-[260px] truncate text-[11px] font-semibold tracking-[-0.01em] text-ink-muted">
                  {frame.name}
                </span>
                {canManage ? (
                  <button
                    type="button"
                    data-canvas-ui="true"
                    disabled={busy}
                    title="Click to switch between Supersedes and Periodic series"
                    className={`rounded-full border px-2 py-0.5 font-mono text-[10px] font-medium transition-colors ${
                      isSeries
                        ? 'border-teal/40 bg-teal-soft text-teal hover:border-teal'
                        : 'border-accent/40 bg-accent-soft text-accent-ink hover:border-accent'
                    }`}
                    onPointerDown={(event) => event.stopPropagation()}
                    onClick={(event) => {
                      event.stopPropagation()
                      handleChangeGroupRelation(
                        frame.groupId,
                        isSeries ? 'supersedes' : 'periodic_series',
                      )
                    }}
                  >
                    {isSeries ? 'Series' : 'Supersedes'}
                  </button>
                ) : (
                  <span
                    className={`rounded-full border px-2 py-0.5 font-mono text-[10px] font-medium ${
                      isSeries
                        ? 'border-teal/40 bg-teal-soft text-teal'
                        : 'border-accent/40 bg-accent-soft text-accent-ink'
                    }`}
                  >
                    {isSeries ? 'Series' : 'Supersedes'}
                  </span>
                )}
              </div>
            </div>
          )
        })}

        {/* Section divider label for unlinked cards when initial tidy layout is active */}
        {standaloneHeaderY !== null ? (
          <div
            className="pointer-events-none absolute left-12 font-mono text-[11px] font-medium uppercase tracking-wider text-ink-faint"
            style={{ top: standaloneHeaderY }}
          >
            Unlinked documents
          </div>
        ) : null}

        {/* 2. Crisp Vector Arrow Layer */}
        <svg
          aria-hidden="true"
          className="pointer-events-none absolute left-0 top-0 overflow-visible"
          width={1}
          height={1}
        >
          {renderedArrows.map(({ edge, geom }) => {
            const isSelected = edge.id === selectedEdgeId
            const isHovered = edge.id === hoveredEdgeId
            const stroke = edgeStrokeColor(edge)
            const isDashed = edge.kind === 'suggestion'
            const dimmed =
              highlightedIds !== null &&
              !isSelected &&
              !isHovered &&
              !highlightedIds.has(edge.id) &&
              !(
                highlightedIds.has(edge.source_document_id) &&
                highlightedIds.has(edge.target_document_id)
              )

            return (
              <g
                key={edge.id}
                style={{ opacity: dimmed ? 0.18 : 1 }}
                className="transition-opacity duration-150"
              >
                {/* Wide clickable hit path */}
                <path
                  d={geom.path}
                  fill="none"
                  stroke="transparent"
                  strokeWidth={18}
                  className="pointer-events-auto cursor-pointer"
                  onPointerDown={(event) => {
                    event.stopPropagation()
                  }}
                  onClick={(event) => {
                    event.stopPropagation()
                    selectEdge(edge.id)
                  }}
                  onPointerEnter={() => setHoveredEdgeId(edge.id)}
                  onPointerLeave={() =>
                    setHoveredEdgeId((current) => (current === edge.id ? null : current))
                  }
                />
                {/* Visible arrow shaft */}
                <path
                  d={geom.path}
                  fill="none"
                  stroke={stroke}
                  strokeWidth={isSelected ? 3 : isHovered ? 2.5 : 2}
                  strokeDasharray={isDashed ? '6 5' : undefined}
                  strokeLinecap="round"
                />
                {/* Crisp triangle arrowhead */}
                <g
                  transform={`translate(${geom.end.x.toFixed(1)} ${geom.end.y.toFixed(1)}) rotate(${geom.tipAngleDeg.toFixed(1)})`}
                >
                  <path
                    d="M -10 -4.8 L 0 0 L -10 4.8 Z"
                    fill={stroke}
                  />
                </g>
              </g>
            )
          })}

          {/* Live rubber-band arrow (while dragging or editing an inline draft) */}
          {liveDraftArrow !== null ? (
            <g>
              <path
                d={liveDraftArrow.geom.path}
                fill="none"
                stroke={liveDraftArrow.color}
                strokeWidth={2.5}
                strokeDasharray="6 4"
                strokeLinecap="round"
              />
              <g
                transform={`translate(${liveDraftArrow.geom.end.x.toFixed(1)} ${liveDraftArrow.geom.end.y.toFixed(1)}) rotate(${liveDraftArrow.geom.tipAngleDeg.toFixed(1)})`}
              >
                <path d="M -10 -5 L 0 0 L -10 5 Z" fill={liveDraftArrow.color} />
              </g>
            </g>
          ) : null}
        </svg>

        {/* 2b. Clickable Arrow Midpoint Labels */}
        {renderedArrows.map(({ edge, geom }) => {
          const isSelected = edge.id === selectedEdgeId
          const isHovered = edge.id === hoveredEdgeId
          const stroke = edgeStrokeColor(edge)
          const dimmed =
            highlightedIds !== null &&
            !isSelected &&
            !isHovered &&
            !highlightedIds.has(edge.id) &&
            !(
              highlightedIds.has(edge.source_document_id) &&
              highlightedIds.has(edge.target_document_id)
            )
          return (
            <button
              key={`label:${edge.id}`}
              type="button"
              data-canvas-ui="true"
              aria-label={`${edgeTypeLabel(edge)}: ${nodeById.get(edge.source_document_id)?.filename ?? 'Unknown'} to ${nodeById.get(edge.target_document_id)?.filename ?? 'Unknown'}`}
              aria-pressed={isSelected}
              className={`pointer-events-auto absolute -translate-x-1/2 -translate-y-1/2 whitespace-nowrap rounded-full border px-2 py-0.5 text-[10px] font-medium shadow-card transition-all ${
                isSelected
                  ? 'z-20 scale-105 border-ink bg-ink text-paper'
                  : 'z-10 border-line bg-surface/95 text-ink hover:border-line-strong'
              }`}
              style={{
                left: geom.mid.x,
                top: geom.mid.y,
                opacity: dimmed ? 0.2 : 1,
                borderColor: isSelected ? undefined : isHovered ? stroke : undefined,
              }}
              onPointerDown={(event) => event.stopPropagation()}
              onClick={(event) => {
                event.stopPropagation()
                selectEdge(edge.id)
              }}
              onPointerEnter={() => setHoveredEdgeId(edge.id)}
              onPointerLeave={() =>
                setHoveredEdgeId((current) => (current === edge.id ? null : current))
              }
            >
              <span
                aria-hidden="true"
                className="mr-1 inline-block h-1.5 w-1.5 rounded-full align-middle"
                style={{ backgroundColor: isSelected ? 'currentColor' : stroke }}
              />
              {edgeTypeLabel(edge)}
            </button>
          )
        })}

        {/* Live Draft Midpoint Pill */}
        {liveDraftArrow !== null ? (
          <div
            className="pointer-events-none absolute z-30 -translate-x-1/2 -translate-y-1/2 whitespace-nowrap rounded-full px-2.5 py-0.5 text-[10px] font-semibold text-white shadow-card"
            style={{
              left: liveDraftArrow.geom.mid.x,
              top: liveDraftArrow.geom.mid.y,
              backgroundColor: liveDraftArrow.color,
            }}
          >
            {liveDraftArrow.label}
          </div>
        ) : null}

        {/* 3. Document Cards */}
        {graphNodes.map((node) => {
          const pos = positions[node.document_id]
          if (pos === undefined) return null
          const isSelected = node.document_id === selectedNodeId
          const isHovered = node.document_id === hoveredNodeId
          const isSnapTarget = liveArrow?.snapTargetId === node.document_id
          const isArrowSource =
            liveArrow?.sourceId === node.document_id ||
            inlineDraft?.sourceId === node.document_id
          const isLatest = node.is_latest === true
          const isSuperseded = node.is_superseded === true
          const dimmed =
            highlightedIds !== null &&
            !highlightedIds.has(node.document_id) &&
            !isSelected &&
            !isHovered &&
            !isSnapTarget
          const badge = versionBadge(node)
          const showPorts =
            canManage && (isHovered || isSelected || tool === 'arrow' || isSnapTarget)

          return (
            <div
              key={node.document_id}
              data-node-id={node.document_id}
              className={`group pointer-events-auto absolute flex items-center gap-3 rounded-xl border px-3 py-2.5 transition-[box-shadow,border-color,opacity] duration-150 ${
                tool === 'arrow' ? 'cursor-crosshair' : 'cursor-grab active:cursor-grabbing'
              } ${
                isSnapTarget
                  ? 'z-30 border-accent bg-accent-soft/60 ring-2 ring-accent/50 shadow-raised'
                  : isSelected || isArrowSource
                    ? 'z-20 border-accent bg-surface ring-2 ring-accent/35 shadow-raised'
                    : isLatest
                      ? 'z-10 border-accent/65 bg-surface shadow-card hover:border-accent hover:shadow-raised'
                      : isSuperseded
                        ? 'z-10 border-line bg-surface/80 shadow-card hover:border-line-strong'
                        : 'z-10 border-line-strong/80 bg-surface shadow-card hover:border-ink/40 hover:shadow-raised'
              }`}
              style={{
                left: pos.x,
                top: pos.y,
                width: CARD_WIDTH,
                height: CARD_HEIGHT,
                opacity: dimmed ? 0.25 : isSuperseded && !isSelected && !isHovered ? 0.8 : 1,
              }}
              onPointerDown={(event) => handleCardPointerDown(event, node.document_id)}
              onPointerEnter={() => setHoveredNodeId(node.document_id)}
              onPointerLeave={() =>
                setHoveredNodeId((current) => (current === node.document_id ? null : current))
              }
              onDoubleClick={(event) => {
                event.stopPropagation()
                selectNode(node.document_id)
                onPreview?.(node.document_id)
              }}
            >
              <div className="shrink-0">
                <FileTypeIcon filename={node.filename} size={30} />
              </div>
              <div className="min-w-0 flex-1">
                <p
                  className="truncate text-[12.5px] font-semibold leading-tight text-ink"
                  title={node.filename}
                >
                  {node.filename}
                </p>
                <div className="mt-1 flex items-center gap-1.5 overflow-hidden">
                  {badge !== null ? (
                    <span
                      className={`shrink-0 rounded-full px-1.5 py-0.5 font-mono text-[9.5px] font-semibold leading-none ${
                        isLatest
                          ? 'bg-accent-soft text-accent-ink'
                          : isSuperseded
                            ? 'bg-sunken text-ink-faint line-through'
                            : 'bg-sunken text-ink-muted'
                      }`}
                    >
                      {badge}
                    </span>
                  ) : null}
                  {node.period_label !== null ? (
                    <span className="shrink-0 truncate font-mono text-[10px] text-ink-muted">
                      {node.period_label}
                    </span>
                  ) : node.primary_entity !== null ? (
                    <span className="truncate text-[10.5px] text-ink-muted">
                      {node.primary_entity}
                    </span>
                  ) : (
                    <span className="truncate text-[10.5px] text-ink-faint">
                      {docCategoryLabel(node.doc_category, node.doc_subtype)}
                    </span>
                  )}
                </div>
              </div>

              {/* 4 Excalidraw-style Interactive Arrow Ports */}
              {PORT_SIDES.map((side) => (
                <button
                  key={side}
                  type="button"
                  aria-label={`Drag arrow from ${node.filename} (${side})`}
                  title={
                    tool === 'arrow'
                      ? `Drag to connect as ${connectOptionFor(activeConnectKind).label}`
                      : 'Drag to connect with an arrow'
                  }
                  className={`absolute h-3 w-3 rounded-full border-2 border-surface bg-accent shadow-sm transition-all duration-150 hover:scale-125 focus-visible:opacity-100 ${portPositionClass(side)} ${
                    showPorts ? 'opacity-100' : 'pointer-events-none opacity-0'
                  }`}
                  style={{ cursor: 'crosshair' }}
                  onPointerDown={(event) => handlePortPointerDown(event, node.document_id, side)}
                />
              ))}
            </div>
          )
        })}
      </div>

      {/* ================================================================= */}
      {/* FLOATING ON-CANVAS UI (ZERO MODALS)                               */}
      {/* ================================================================= */}

      {/* Top-Left: Quick Search + Edge Visibility Chips */}
      <div
        data-canvas-ui="true"
        className="pointer-events-auto absolute left-3 top-3 z-30 flex max-w-[min(19rem,calc(100%-1.5rem))] flex-col items-start gap-1.5"
      >
        <div className="relative w-64 max-w-full">
          <div className="flex items-center gap-1.5 rounded-full border border-line bg-surface/95 px-2.5 py-1 shadow-card backdrop-blur focus-within:border-line-strong">
            <Search
              aria-hidden="true"
              className="shrink-0 text-ink-faint"
              size={14}
              strokeWidth={1.8}
            />
            <input
              ref={searchInputRef}
              type="search"
              role="combobox"
              aria-label="Search graph documents"
              aria-autocomplete="list"
              aria-expanded={searchVisible}
              aria-controls="graph-search-results"
              placeholder="Find document…"
              autoComplete="off"
              spellCheck={false}
              className="h-6 w-full min-w-0 bg-transparent text-xs text-ink outline-none placeholder:text-ink-faint [&::-webkit-search-cancel-button]:appearance-none"
              value={searchQuery}
              onChange={(event) => {
                setSearchQuery(event.target.value)
                setSearchOpen(true)
              }}
              onFocus={() => setSearchOpen(true)}
              onBlur={() => setSearchOpen(false)}
              onKeyDown={handleSearchKeyDown}
            />
            {searchTerm !== '' ? (
              <>
                <span
                  className="shrink-0 font-mono text-[0.65rem] text-ink-faint"
                  title={`${searchMatches.length} matching ${searchMatches.length === 1 ? 'document' : 'documents'}`}
                >
                  {searchMatches.length}
                </span>
                <button
                  type="button"
                  className="btn-icon h-5 w-5 shrink-0"
                  aria-label="Clear graph search"
                  onMouseDown={(event) => event.preventDefault()}
                  onClick={() => {
                    setSearchQuery('')
                    setSearchOpen(false)
                    searchInputRef.current?.focus()
                  }}
                >
                  <X aria-hidden="true" size={12} />
                </button>
              </>
            ) : null}
          </div>

          {searchVisible ? (
            <div
              id="graph-search-results"
              role="listbox"
              aria-label="Graph search results"
              className="absolute left-0 top-full z-40 mt-1.5 max-h-64 w-full overflow-auto rounded-card border border-line bg-surface p-1 shadow-raised"
            >
              {searchMatches.length === 0 ? (
                <p className="px-2 py-1.5 text-xs text-ink-muted">No matching documents</p>
              ) : (
                searchMatches.slice(0, 8).map((node) => {
                  const meta = [node.period_label, node.primary_entity]
                    .filter((value): value is string => value !== null && value.trim() !== '')
                    .join(' · ')
                  return (
                    <button
                      key={node.document_id}
                      type="button"
                      role="option"
                      aria-selected={selectedNodeId === node.document_id}
                      className="flex w-full items-center gap-2 rounded-control px-2 py-1 text-left text-xs text-ink-muted hover:bg-sunken hover:text-ink"
                      onMouseDown={(event) => event.preventDefault()}
                      onClick={() => focusNode(node.document_id)}
                    >
                      <FileTypeIcon filename={node.filename} size={18} />
                      <span className="min-w-0 flex-1 truncate font-medium text-ink">
                        {node.filename}
                      </span>
                      {meta !== '' ? (
                        <span className="shrink-0 truncate text-[0.65rem] text-ink-faint">
                          {meta}
                        </span>
                      ) : null}
                    </button>
                  )
                })
              )}
            </div>
          ) : null}
        </div>

        <div className="flex flex-wrap items-center gap-1">
          {EDGE_FILTER_KINDS.map((entry) => (
            <button
              key={entry.kind}
              type="button"
              className={
                activeKinds[entry.kind]
                  ? 'chip-active h-6 px-2 text-[11px]'
                  : 'chip h-6 px-2 text-[11px]'
              }
              aria-pressed={activeKinds[entry.kind]}
              onClick={() =>
                setActiveKinds((current) => ({
                  ...current,
                  [entry.kind]: !current[entry.kind],
                }))
              }
            >
              <span
                aria-hidden="true"
                className="h-1.5 w-1.5 rounded-full"
                style={{
                  backgroundColor: activeKinds[entry.kind] ? 'currentColor' : entry.dotColor,
                }}
              />
              {entry.label}
              <span className="font-mono text-[10px] opacity-70">{edgeCounts[entry.kind]}</span>
            </button>
          ))}
        </div>
      </div>

      {/* Top-Center / Top-Right: Excalidraw Tool & On-Canvas Connection Type Dock */}
      {canManage ? (
        <div
          data-canvas-ui="true"
          role="toolbar"
          aria-label="Canvas arrow tools"
          className="pointer-events-auto absolute right-3 top-3 z-30 flex max-w-[calc(100%-19rem)] flex-wrap items-center gap-1 rounded-2xl border border-line bg-surface/95 p-1 shadow-raised backdrop-blur"
        >
          <button
            type="button"
            className={`inline-flex h-8 items-center gap-1.5 rounded-xl px-2.5 text-xs font-medium transition-colors ${
              tool === 'select'
                ? 'bg-ink text-paper'
                : 'text-ink-muted hover:bg-sunken hover:text-ink'
            }`}
            aria-pressed={tool === 'select'}
            title="Select & drag cards (V)"
            onClick={() => setTool('select')}
          >
            <MousePointer2 aria-hidden="true" size={14} strokeWidth={1.8} />
            Select
          </button>
          <button
            type="button"
            className={`inline-flex h-8 items-center gap-1.5 rounded-xl px-2.5 text-xs font-medium transition-colors ${
              tool === 'arrow'
                ? 'bg-ink text-paper'
                : 'text-ink-muted hover:bg-sunken hover:text-ink'
            }`}
            aria-pressed={tool === 'arrow'}
            title="Draw connecting arrow (A)"
            onClick={() => setTool('arrow')}
          >
            <ArrowUpRight aria-hidden="true" size={14} strokeWidth={1.9} />
            Arrow
          </button>

          <span aria-hidden="true" className="mx-0.5 h-5 w-px bg-line" />

          <div
            role="radiogroup"
            aria-label="Arrow connection type"
            className="flex flex-wrap items-center gap-1"
          >
            {CONNECT_OPTIONS.map((option) => {
              const active = activeConnectKind === option.kind && tool === 'arrow'
              const selectedKind = activeConnectKind === option.kind
              return (
                <button
                  key={option.kind}
                  type="button"
                  role="radio"
                  aria-checked={selectedKind}
                  title={`${option.label} — ${option.hint} (Key ${option.shortcut})`}
                  className={`inline-flex h-7 items-center gap-1.5 rounded-xl border px-2 text-[11.5px] font-medium transition-colors ${
                    active
                      ? 'border-transparent bg-accent-soft text-accent-ink ring-1 ring-accent/40'
                      : selectedKind
                        ? 'border-line-strong bg-sunken text-ink'
                        : 'border-transparent text-ink-muted hover:bg-sunken hover:text-ink'
                  }`}
                  onClick={() => pickConnectionOptionOnCanvas(option.kind)}
                >
                  <span
                    aria-hidden="true"
                    className="h-2 w-2 rounded-full"
                    style={{ backgroundColor: option.color }}
                  />
                  {option.shortLabel}
                </button>
              )
            })}
          </div>
        </div>
      ) : null}

      {/* Bottom-Right: Excalidraw Zoom & Tidy Controls */}
      <div
        data-canvas-ui="true"
        className="pointer-events-auto absolute bottom-3 right-3 z-30 flex items-center gap-1 rounded-full border border-line bg-surface/95 p-1 shadow-card backdrop-blur"
      >
        <span className="hidden px-2 font-mono text-[10.5px] text-ink-faint sm:inline">
          {`${graphNodes.length} ${graphNodes.length === 1 ? 'doc' : 'docs'} · ${visibleEdges.length} ${visibleEdges.length === 1 ? 'arrow' : 'arrows'}`}
        </span>
        <button
          type="button"
          className="btn-icon h-7 w-7"
          aria-label="Zoom out"
          onClick={() => zoomBy(0.82)}
        >
          <Minus aria-hidden="true" size={14} strokeWidth={1.8} />
        </button>
        <span className="w-10 text-center font-mono text-[11px] text-ink-muted">
          {Math.round(camera.zoom * 100)}%
        </span>
        <button
          type="button"
          className="btn-icon h-7 w-7"
          aria-label="Zoom in"
          onClick={() => zoomBy(1.22)}
        >
          <Plus aria-hidden="true" size={14} strokeWidth={1.8} />
        </button>
        <button
          type="button"
          className="btn-icon h-7 w-7"
          aria-label="Fit view"
          title="Fit all cards in view"
          onClick={handleFitView}
        >
          <Maximize aria-hidden="true" size={14} strokeWidth={1.8} />
        </button>
        <button
          type="button"
          className="btn-icon h-7 w-7"
          aria-label="Tidy layout"
          title="Auto-arrange cards cleanly"
          onClick={handleTidyLayout}
        >
          <LayoutGrid aria-hidden="true" size={14} strokeWidth={1.8} />
        </button>
      </div>

      {/* Loading / Error / Empty States */}
      {loading && graph === null ? (
        <div className="pointer-events-none absolute inset-0 flex items-center justify-center">
          <span className="rounded-full border border-line bg-surface px-3 py-1.5 text-xs text-ink-muted shadow-card">
            Loading canvas…
          </span>
        </div>
      ) : null}

      {error !== null && graph === null ? (
        <div
          data-canvas-ui="true"
          className="pointer-events-auto absolute inset-0 flex items-center justify-center"
        >
          <div className="max-w-sm rounded-card border border-line bg-surface px-4 py-3 text-center shadow-card">
            <p className="text-sm text-ink-muted">{error}</p>
            <button
              type="button"
              className="btn btn-secondary mt-2 h-8 px-3 text-xs"
              onClick={() => {
                setLoading(true)
                setError(null)
                setReloadTick((tick) => tick + 1)
              }}
            >
              Retry
            </button>
          </div>
        </div>
      ) : null}

      {graph !== null && graphNodes.length === 0 ? (
        <div className="pointer-events-none absolute inset-0 flex items-center justify-center">
          <p className="rounded-card border border-dashed border-line-strong bg-surface/85 px-4 py-3 text-sm text-ink-muted">
            No documents on the canvas yet.
          </p>
        </div>
      ) : null}

      {/* ================================================================= */}
      {/* ON-CANVAS FLOATING CONTEXT BARS (NO MODALS!)                      */}
      {/* ================================================================= */}

      {/* A. Inline On-Canvas Connection Bar (replaces modal popup!) */}
      {inlineDraft !== null ? (
        <aside
          data-canvas-ui="true"
          aria-label="Connect documents"
          className="pointer-events-auto absolute bottom-3 left-3 z-30 w-[min(36rem,calc(100%-1.5rem))] rounded-2xl border border-accent/40 bg-surface/98 p-3 shadow-raised backdrop-blur"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 flex-1 items-center gap-1.5 text-xs">
              <span className="inline-flex min-w-0 max-w-[42%] items-center gap-1.5 rounded-lg border border-line bg-sunken px-2 py-1 font-medium text-ink">
                <FileTypeIcon filename={draftSource?.filename ?? ''} size={16} />
                <span className="truncate">{draftSource?.filename ?? 'Unknown'}</span>
              </span>
              <button
                type="button"
                className="btn-icon h-7 w-7 shrink-0"
                aria-label="Swap direction"
                title="Swap arrow direction"
                disabled={inlineDraft.targetId === '' || busy}
                onClick={() =>
                  setInlineDraft((current) =>
                    current === null || current.targetId === ''
                      ? current
                      : {
                          ...current,
                          sourceId: current.targetId,
                          targetId: current.sourceId,
                        },
                  )
                }
              >
                <ArrowLeftRight aria-hidden="true" size={14} strokeWidth={1.8} />
              </button>
              <select
                aria-label="Target document"
                className="field h-7 min-w-0 flex-1 rounded-lg py-0 pl-2 pr-7 text-xs"
                value={inlineDraft.targetId}
                disabled={busy}
                onChange={(event) =>
                  setInlineDraft((current) =>
                    current === null ? null : { ...current, targetId: event.target.value },
                  )
                }
              >
                {draftTargetOptions.length === 0 ? (
                  <option value="">No other documents</option>
                ) : null}
                {draftTargetOptions.map((node) => (
                  <option key={node.document_id} value={node.document_id}>
                    {node.filename}
                  </option>
                ))}
              </select>
            </div>
            <button
              type="button"
              className="btn-icon h-7 w-7 shrink-0"
              aria-label="Cancel connection"
              disabled={busy}
              onClick={() => {
                setInlineDraft(null)
                setActionError(null)
              }}
            >
              <X aria-hidden="true" size={14} />
            </button>
          </div>

          <div
            role="radiogroup"
            aria-label="Connection type"
            className="mt-2.5 flex flex-wrap items-center gap-1.5"
          >
            {CONNECT_OPTIONS.map((option) => {
              const checked = inlineDraft.kind === option.kind
              return (
                <button
                  key={option.kind}
                  type="button"
                  role="radio"
                  aria-checked={checked}
                  disabled={busy}
                  className={`inline-flex h-7 items-center gap-1.5 rounded-full border px-2.5 text-xs font-medium transition-colors ${
                    checked
                      ? 'border-accent bg-accent-soft text-accent-ink'
                      : 'border-line bg-surface text-ink-muted hover:border-line-strong hover:text-ink'
                  }`}
                  onClick={() => {
                    setActiveConnectKind(option.kind)
                    setInlineDraft((current) =>
                      current === null ? null : { ...current, kind: option.kind },
                    )
                  }}
                >
                  <span
                    aria-hidden="true"
                    className="h-2 w-2 rounded-full"
                    style={{ backgroundColor: option.color }}
                  />
                  {option.label}
                </button>
              )
            })}
          </div>

          <div className="mt-2.5 flex flex-wrap items-center gap-2">
            <input
              type="text"
              aria-label="Connection note"
              className="field h-8 min-w-[10rem] flex-1 rounded-full py-0 text-xs"
              maxLength={500}
              placeholder="Optional note…"
              value={inlineDraft.note}
              disabled={busy}
              onChange={(event) =>
                setInlineDraft((current) =>
                  current === null ? null : { ...current, note: event.target.value },
                )
              }
              onKeyDown={(event) => {
                if (event.key === 'Enter' && inlineDraft.targetId !== '' && !busy) {
                  event.preventDefault()
                  void saveConnectionDirect(
                    inlineDraft.sourceId,
                    inlineDraft.targetId,
                    inlineDraft.kind,
                    inlineDraft.note,
                  )
                }
              }}
            />
            <button
              type="button"
              className="btn btn-primary h-8 px-3.5 text-xs"
              disabled={busy || inlineDraft.targetId === ''}
              onClick={() =>
                void saveConnectionDirect(
                  inlineDraft.sourceId,
                  inlineDraft.targetId,
                  inlineDraft.kind,
                  inlineDraft.note,
                )
              }
            >
              <Check aria-hidden="true" size={13} />
              {busy ? 'Connecting…' : 'Connect'}
            </button>
          </div>

          {actionError !== null ? (
            <p className="mt-1.5 text-[11px] text-danger">{actionError}</p>
          ) : null}
        </aside>
      ) : null}

      {/* B. Selected Document Card Floating Bar */}
      {selectedNode !== null && inlineDraft === null ? (
        <aside
          data-canvas-ui="true"
          aria-label="Document details"
          className="pointer-events-auto absolute bottom-3 left-3 z-30 w-[min(22rem,calc(100%-1.5rem))] rounded-2xl border border-line bg-surface/98 p-3 shadow-raised backdrop-blur"
        >
          <div className="flex items-start justify-between gap-2.5">
            <div className="min-w-0">
              <div className="flex min-w-0 items-center gap-2">
                <FileTypeIcon filename={selectedNode.filename} size={22} />
                <p className="truncate text-sm font-semibold text-ink">{selectedNode.filename}</p>
              </div>
              {selectedNode.title !== null && selectedNode.title.trim() !== '' ? (
                <p className="mt-0.5 truncate text-xs text-ink-muted">{selectedNode.title}</p>
              ) : null}
            </div>
            <button
              type="button"
              className="btn-icon h-7 w-7 shrink-0"
              aria-label="Close document details"
              onClick={() => setSelectedNodeId(null)}
            >
              <X aria-hidden="true" size={14} />
            </button>
          </div>

          <div className="mt-2 flex flex-wrap items-center gap-1.5">
            {selectedNode.primary_entity !== null ? (
              <span className="stamp">{selectedNode.primary_entity}</span>
            ) : null}
            <span className="stamp">
              {docCategoryLabel(selectedNode.doc_category, selectedNode.doc_subtype)}
            </span>
            {selectedNode.period_label !== null ? (
              <span className="stamp">{selectedNode.period_label}</span>
            ) : null}
            {versionBadge(selectedNode) !== null ? (
              <span className="stamp text-accent-ink">{versionBadge(selectedNode)}</span>
            ) : null}
          </div>

          <p className="mt-2 text-[0.7rem] text-ink-muted">
            {connectionsForSelectedNode.length}{' '}
            {connectionsForSelectedNode.length === 1 ? 'arrow' : 'arrows'}
          </p>

          {connectionsForSelectedNode.length > 0 ? (
            <ul className="mt-1.5 max-h-28 space-y-1 overflow-y-auto pr-0.5">
              {connectionsForSelectedNode.map((edge) => {
                const outgoing = edge.source_document_id === selectedNode.document_id
                const peerId = outgoing ? edge.target_document_id : edge.source_document_id
                const peerName = nodeById.get(peerId)?.filename ?? 'Unknown'
                return (
                  <li
                    key={edge.id}
                    className="flex items-center justify-between gap-1.5 rounded-lg border border-line bg-sunken/70 px-2 py-1 text-[11px]"
                  >
                    <button
                      type="button"
                      className="flex min-w-0 flex-1 items-center gap-1.5 text-left hover:text-ink"
                      onClick={() => selectEdge(edge.id)}
                    >
                      <span
                        aria-hidden="true"
                        className="h-1.5 w-1.5 shrink-0 rounded-full"
                        style={{ backgroundColor: edgeStrokeColor(edge) }}
                      />
                      <span className="shrink-0 font-medium text-ink">{edgeTypeLabel(edge)}</span>
                      <span aria-hidden="true" className="text-ink-faint">
                        {outgoing ? '→' : '←'}
                      </span>
                      <span className="truncate text-ink-muted">{peerName}</span>
                    </button>
                    {canManage && edge.kind !== 'suggestion' ? (
                      <button
                        type="button"
                        disabled={busy}
                        aria-label={`Unlink ${edgeTypeLabel(edge)} with ${peerName}`}
                        title="Unlink connection"
                        className="btn-icon h-5 w-5 shrink-0 text-ink-faint hover:text-danger"
                        onClick={() => handleDeleteOrUnlinkEdge(edge)}
                      >
                        <Unlink aria-hidden="true" size={11} />
                      </button>
                    ) : null}
                  </li>
                )
              })}
            </ul>
          ) : null}

          {actionError !== null ? (
            <p className="mt-1.5 text-[11px] text-danger">{actionError}</p>
          ) : null}

          <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
            {canView && onPreview !== undefined ? (
              <button
                type="button"
                className="btn btn-secondary h-7 px-2.5 text-xs"
                onClick={() => onPreview(selectedNode.document_id)}
              >
                <Eye aria-hidden="true" size={13} />
                Preview
              </button>
            ) : null}
            {onInspectVersions !== undefined ? (
              <button
                type="button"
                className="btn btn-secondary h-7 px-2.5 text-xs"
                onClick={() => onInspectVersions(selectedNode.document_id)}
              >
                <GitBranch aria-hidden="true" size={13} />
                Versions
              </button>
            ) : null}
            {canManage ? (
              <button
                type="button"
                className="btn btn-primary h-7 px-2.5 text-xs"
                disabled={busy}
                onClick={() => openInlineConnect(selectedNode.document_id, null)}
              >
                <Link2 aria-hidden="true" size={13} />
                Link
              </button>
            ) : null}
            {canManage && selectedNode.version_group_id !== null ? (
              <button
                type="button"
                className="btn btn-danger h-7 px-2.5 text-xs"
                disabled={busy}
                onClick={() => handleUnlinkDocument(selectedNode.document_id)}
              >
                <Unlink aria-hidden="true" size={13} />
                Unlink
              </button>
            ) : null}
          </div>
        </aside>
      ) : null}

      {/* C. Selected Arrow Floating Bar (with inline type toggle / confirm / unlink) */}
      {selectedEdge !== null && inlineDraft === null ? (
        <aside
          data-canvas-ui="true"
          aria-label="Connection details"
          className="pointer-events-auto absolute bottom-3 left-3 z-30 w-[min(25rem,calc(100%-1.5rem))] rounded-2xl border border-line bg-surface/98 p-3 shadow-raised backdrop-blur"
        >
          <div className="flex items-start justify-between gap-2.5">
            <div className="min-w-0">
              <p className="text-xs font-semibold text-ink">{edgeTypeLabel(selectedEdge)}</p>
              <div className="mt-1 flex flex-wrap items-center gap-x-1.5 gap-y-1 text-xs text-ink-muted">
                <span className="inline-flex min-w-0 max-w-full items-center gap-1">
                  <FileTypeIcon
                    filename={
                      (suggestionSwapped ? selectedEdgeTarget : selectedEdgeSource)?.filename ?? ''
                    }
                    size={16}
                  />
                  <span className="truncate font-medium text-ink">
                    {(suggestionSwapped ? selectedEdgeTarget : selectedEdgeSource)?.filename ??
                      'Unknown'}
                  </span>
                </span>
                <span aria-hidden="true" className="shrink-0 text-ink-faint">
                  →
                </span>
                <span className="inline-flex min-w-0 max-w-full items-center gap-1">
                  <FileTypeIcon
                    filename={
                      (suggestionSwapped ? selectedEdgeSource : selectedEdgeTarget)?.filename ?? ''
                    }
                    size={16}
                  />
                  <span className="truncate font-medium text-ink">
                    {(suggestionSwapped ? selectedEdgeSource : selectedEdgeTarget)?.filename ??
                      'Unknown'}
                  </span>
                </span>
              </div>
            </div>
            <button
              type="button"
              className="btn-icon h-7 w-7 shrink-0"
              aria-label="Close connection details"
              onClick={() => setSelectedEdgeId(null)}
            >
              <X aria-hidden="true" size={14} />
            </button>
          </div>

          {selectedEdge.reasons.length > 0 ? (
            <p className="mt-1.5 text-[11px] text-ink-muted">
              {selectedEdge.reasons.join(' · ')}
            </p>
          ) : null}
          {selectedEdge.label !== null && selectedEdge.label.trim() !== '' ? (
            <p className="mt-1 line-clamp-2 text-[11px] text-ink-muted">“{selectedEdge.label}”</p>
          ) : null}
          {actionError !== null ? (
            <p className="mt-1 text-[11px] text-danger">{actionError}</p>
          ) : null}

          {/* Inline on-canvas Supersedes <-> Series switcher for version arrows */}
          {(selectedEdge.kind === 'version_supersedes' ||
            selectedEdge.kind === 'version_periodic_series') &&
          selectedEdge.group_id !== null &&
          canManage ? (
            <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                disabled={busy}
                className={
                  selectedEdge.kind === 'version_supersedes'
                    ? 'chip-active h-7 px-2.5 text-xs'
                    : 'chip h-7 px-2.5 text-xs'
                }
                onClick={() =>
                  handleChangeGroupRelation(selectedEdge.group_id!, 'supersedes')
                }
              >
                Supersedes
              </button>
              <button
                type="button"
                disabled={busy}
                className={
                  selectedEdge.kind === 'version_periodic_series'
                    ? 'chip-active h-7 px-2.5 text-xs'
                    : 'chip h-7 px-2.5 text-xs'
                }
                onClick={() =>
                  handleChangeGroupRelation(selectedEdge.group_id!, 'periodic_series')
                }
              >
                Periodic series
              </button>
              {onInspectVersions !== undefined ? (
                <button
                  type="button"
                  className="btn btn-secondary h-7 px-2.5 text-xs"
                  onClick={() => onInspectVersions(selectedEdge.source_document_id)}
                >
                  <GitBranch aria-hidden="true" size={13} />
                  Versions
                </button>
              ) : null}
              <button
                type="button"
                className="btn btn-danger h-7 px-2.5 text-xs"
                disabled={busy}
                onClick={() => handleDeleteOrUnlinkEdge(selectedEdge)}
              >
                <Trash2 aria-hidden="true" size={12} />
                Unlink
              </button>
            </div>
          ) : null}

          {/* Inline relation remove */}
          {selectedEdge.kind === 'relation' && canManage ? (
            <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                className="btn btn-danger h-7 px-2.5 text-xs"
                disabled={busy}
                onClick={() => handleDeleteOrUnlinkEdge(selectedEdge)}
              >
                <Trash2 aria-hidden="true" size={12} />
                Remove connection
              </button>
            </div>
          ) : null}

          {/* Inline AI suggestion options (Supersedes / Series + Swap + Confirm / Dismiss) */}
          {selectedEdge.kind === 'suggestion' && canManage ? (
            <div className="mt-2.5 space-y-2">
              <div className="flex flex-wrap items-center gap-1.5">
                {(['supersedes', 'periodic_series'] as const).map((rel) => {
                  const currentRel =
                    suggestionRelationOverride ?? selectedEdge.suggested_relation ?? 'supersedes'
                  return (
                    <button
                      key={rel}
                      type="button"
                      disabled={busy}
                      className={
                        currentRel === rel
                          ? 'chip-active h-6 px-2.5 text-[11px]'
                          : 'chip h-6 px-2.5 text-[11px]'
                      }
                      onClick={() => setSuggestionRelationOverride(rel)}
                    >
                      {rel === 'supersedes' ? 'Supersedes' : 'Periodic series'}
                    </button>
                  )
                })}
                <button
                  type="button"
                  disabled={busy}
                  className="chip h-6 px-2 text-[11px]"
                  onClick={() => setSuggestionSwapped((current) => !current)}
                >
                  <ArrowLeftRight aria-hidden="true" size={11} />
                  Swap
                </button>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  className="btn btn-secondary h-7 px-2.5 text-xs"
                  disabled={busy}
                  onClick={() => handleDismissSuggestion(selectedEdge)}
                >
                  <X aria-hidden="true" size={13} />
                  Dismiss
                </button>
                <button
                  type="button"
                  className="btn btn-primary h-7 px-2.5 text-xs"
                  disabled={busy}
                  onClick={() => handleConfirmSuggestion(selectedEdge)}
                >
                  <Check aria-hidden="true" size={13} />
                  Confirm
                </button>
              </div>
            </div>
          ) : null}
        </aside>
      ) : null}

      {/* Compact contextual hint when Arrow tool is active and nothing else covers bottom-left */}
      {tool === 'arrow' &&
      selectedNode === null &&
      selectedEdge === null &&
      inlineDraft === null ? (
        <div className="pointer-events-none absolute bottom-3 left-3 z-20 flex items-center gap-1.5 rounded-full border border-line bg-surface/95 px-3 py-1 text-[11px] text-ink-muted shadow-card">
          <span
            aria-hidden="true"
            className="h-2 w-2 rounded-full"
            style={{ backgroundColor: connectOptionFor(activeConnectKind).color }}
          />
          Drag from any card to another to connect as{' '}
          <strong className="font-semibold text-ink">
            {connectOptionFor(activeConnectKind).label}
          </strong>
        </div>
      ) : null}

      {/* Keyboard / screen-reader quick index */}
      <div className="sr-only focus-within:not-sr-only focus-within:pointer-events-auto focus-within:absolute focus-within:left-3 focus-within:top-24 focus-within:z-40 focus-within:max-h-64 focus-within:w-[min(20rem,calc(100%-1.5rem))] focus-within:overflow-auto focus-within:rounded-card focus-within:border focus-within:border-line focus-within:bg-surface focus-within:p-3 focus-within:shadow-raised">
        <p className="text-xs font-semibold text-ink">Canvas documents</p>
        <ul aria-label="Graph documents" className="mt-1 space-y-0.5">
          {graphNodes.map((node) => (
            <li key={node.document_id}>
              <button
                type="button"
                className="w-full truncate rounded px-1 py-0.5 text-left text-xs text-ink-muted hover:text-ink"
                aria-pressed={selectedNodeId === node.document_id}
                onClick={() => selectNode(node.document_id)}
              >
                Select {node.filename}
                {node.is_superseded ? ' (superseded)' : ''}
              </button>
            </li>
          ))}
        </ul>
      </div>
    </div>
  )
}
