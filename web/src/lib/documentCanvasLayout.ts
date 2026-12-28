/**
 * Deterministic structured layout, port-to-port arrow routing, and viewport
 * camera math for the Excalidraw-style interactive document canvas.
 */

import type { DocumentGraphEdge, DocumentGraphNode } from '../types'
import { docCategoryLabel, documentType } from './visuals'

export const CARD_WIDTH = 236
export const CARD_HEIGHT = 78

export const GROUP_CARD_GAP_X = 112
export const GROUP_PADDING_X = 28
export const GROUP_PADDING_TOP = 44
export const GROUP_PADDING_BOTTOM = 24
export const ROW_GAP_Y = 56
export const GRID_COLUMNS = 4
export const GRID_GAP_X = 40
export const GRID_GAP_Y = 30
export const SECTION_GAP_Y = 64

export type PortSide = 'top' | 'right' | 'bottom' | 'left'

export interface CanvasPoint {
  x: number
  y: number
}

export interface CanvasRect {
  x: number
  y: number
  width: number
  height: number
}

export interface CanvasCamera {
  /** Screen-space X translation in CSS pixels. */
  x: number
  /** Screen-space Y translation in CSS pixels. */
  y: number
  /** Uniform scale factor. */
  zoom: number
}

export interface CanvasGroupFrame {
  groupId: string
  name: string
  relationKind: string
  x: number
  y: number
  width: number
  height: number
}

export interface CanvasBounds {
  minX: number
  minY: number
  maxX: number
  maxY: number
  width: number
  height: number
}

export interface CanvasLayoutResult {
  positions: Record<string, CanvasPoint>
  frames: CanvasGroupFrame[]
  standaloneHeaderY: number | null
  bounds: CanvasBounds
}

export interface ArrowGeometry {
  path: string
  start: CanvasPoint
  end: CanvasPoint
  mid: CanvasPoint
  /** Unit vector pointing into the target (for arrowhead orientation). */
  tipAngleDeg: number
  sourceSide: PortSide
  targetSide: PortSide
}

const STORAGE_PREFIX = 'retriv:doc-canvas:v1:'

function storageKey(workspaceId: string): string {
  return `${STORAGE_PREFIX}${workspaceId}`
}

export function loadSavedCanvasPositions(workspaceId: string): Record<string, CanvasPoint> {
  if (typeof window === 'undefined') return {}
  try {
    const raw = window.localStorage.getItem(storageKey(workspaceId))
    if (raw === null) return {}
    const parsed: unknown = JSON.parse(raw)
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) return {}
    const clean: Record<string, CanvasPoint> = {}
    for (const [id, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (
        typeof value === 'object' &&
        value !== null &&
        typeof (value as { x?: unknown }).x === 'number' &&
        typeof (value as { y?: unknown }).y === 'number' &&
        Number.isFinite((value as { x: number }).x) &&
        Number.isFinite((value as { y: number }).y)
      ) {
        clean[id] = { x: (value as { x: number }).x, y: (value as { y: number }).y }
      }
    }
    return clean
  } catch {
    return {}
  }
}

export function saveCanvasPositions(
  workspaceId: string,
  positions: Record<string, CanvasPoint>,
): void {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(storageKey(workspaceId), JSON.stringify(positions))
  } catch {
    // Storage quota or private browsing; non-fatal.
  }
}

export function clearSavedCanvasPositions(workspaceId: string): void {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.removeItem(storageKey(workspaceId))
  } catch {
    // Non-fatal.
  }
}

function compareNodesAlpha(a: DocumentGraphNode, b: DocumentGraphNode): number {
  const byName = a.filename.localeCompare(b.filename, undefined, { numeric: true, sensitivity: 'base' })
  if (byName !== 0) return byName
  return a.document_id.localeCompare(b.document_id)
}

function compareGroupMembers(a: DocumentGraphNode, b: DocumentGraphNode): number {
  const rankA = a.version_rank ?? Number.MAX_SAFE_INTEGER
  const rankB = b.version_rank ?? Number.MAX_SAFE_INTEGER
  if (rankA !== rankB) return rankA - rankB
  return compareNodesAlpha(a, b)
}

/**
 * Computes a clean, Excalidraw-style structured layout:
 * 1. Version groups arranged as horizontal left-to-right chains (oldest -> newest)
 *    wrapped in labeled group frames.
 * 2. Non-version connected clusters arranged in tidy topological rows.
 * 3. Standalone documents arranged in an aligned multi-column grid below.
 */
export function computeCanvasLayout(
  nodes: readonly DocumentGraphNode[],
  edges: readonly DocumentGraphEdge[],
): CanvasLayoutResult {
  const positions: Record<string, CanvasPoint> = {}
  const frames: CanvasGroupFrame[] = []
  let standaloneHeaderY: number | null = null

  if (nodes.length === 0) {
    return {
      positions,
      frames,
      standaloneHeaderY,
      bounds: { minX: 0, minY: 0, maxX: 0, maxY: 0, width: 0, height: 0 },
    }
  }

  const nodeById = new Map<string, DocumentGraphNode>()
  for (const node of nodes) nodeById.set(node.document_id, node)

  const placed = new Set<string>()
  let cursorY = 48

  // 1. Version groups: each group is one horizontal timeline row (rank 1 -> N).
  const groupBuckets = new Map<string, DocumentGraphNode[]>()
  for (const node of nodes) {
    if (node.version_group_id !== null) {
      const list = groupBuckets.get(node.version_group_id)
      if (list !== undefined) list.push(node)
      else groupBuckets.set(node.version_group_id, [node])
    }
  }

  const sortedGroups = Array.from(groupBuckets.entries())
    .filter(([, members]) => members.length >= 2)
    .map(([groupId, members]) => {
      const ordered = [...members].sort(compareGroupMembers)
      const sample = ordered[ordered.length - 1]
      const name = sample.version_group_name ?? sample.filename
      const relationKind = sample.version_relation_kind ?? 'supersedes'
      return { groupId, name, relationKind, members: ordered }
    })
    .sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' }))

  for (const group of sortedGroups) {
    const startX = 48 + GROUP_PADDING_X
    const cardY = cursorY + GROUP_PADDING_TOP
    for (let idx = 0; idx < group.members.length; idx += 1) {
      const member = group.members[idx]
      positions[member.document_id] = {
        x: startX + idx * (CARD_WIDTH + GROUP_CARD_GAP_X),
        y: cardY,
      }
      placed.add(member.document_id)
    }

    const rowWidth =
      group.members.length * CARD_WIDTH + (group.members.length - 1) * GROUP_CARD_GAP_X
    const frameHeight = GROUP_PADDING_TOP + CARD_HEIGHT + GROUP_PADDING_BOTTOM
    frames.push({
      groupId: group.groupId,
      name: group.name,
      relationKind: group.relationKind,
      x: 48,
      y: cursorY,
      width: rowWidth + GROUP_PADDING_X * 2,
      height: frameHeight,
    })
    cursorY += frameHeight + ROW_GAP_Y
  }

  // 2. Remaining connected components (linked by relations or suggestions).
  const unplacedAdjacency = new Map<string, Set<string>>()
  const inDegree = new Map<string, number>()
  const outgoing = new Map<string, string[]>()

  for (const edge of edges) {
    const src = edge.source_document_id
    const dst = edge.target_document_id
    if (src === dst) continue
    if (!nodeById.has(src) || !nodeById.has(dst)) continue
    if (placed.has(src) || placed.has(dst)) continue

    if (!unplacedAdjacency.has(src)) unplacedAdjacency.set(src, new Set())
    if (!unplacedAdjacency.has(dst)) unplacedAdjacency.set(dst, new Set())
    unplacedAdjacency.get(src)!.add(dst)
    unplacedAdjacency.get(dst)!.add(src)

    inDegree.set(src, inDegree.get(src) ?? 0)
    inDegree.set(dst, (inDegree.get(dst) ?? 0) + 1)
    const out = outgoing.get(src)
    if (out !== undefined) out.push(dst)
    else outgoing.set(src, [dst])
  }

  const visited = new Set<string>()
  const connectedIds = Array.from(unplacedAdjacency.keys()).sort((a, b) =>
    compareNodesAlpha(nodeById.get(a)!, nodeById.get(b)!),
  )

  for (const seed of connectedIds) {
    if (visited.has(seed)) continue
    const component: string[] = []
    const queue = [seed]
    visited.add(seed)
    while (queue.length > 0) {
      const current = queue.shift()!
      component.push(current)
      for (const neighbor of unplacedAdjacency.get(current) ?? []) {
        if (!visited.has(neighbor)) {
          visited.add(neighbor)
          queue.push(neighbor)
        }
      }
    }

    // Assign clean left-to-right columns by BFS depth from roots (nodes with lowest in-degree).
    const compSet = new Set(component)
    const roots = component
      .filter((id) => (inDegree.get(id) ?? 0) === 0)
      .sort((a, b) => compareNodesAlpha(nodeById.get(a)!, nodeById.get(b)!))
    const bfsQueue = roots.length > 0 ? [...roots] : [component[0]]
    const depth = new Map<string, number>()
    for (const root of bfsQueue) depth.set(root, 0)

    while (bfsQueue.length > 0) {
      const current = bfsQueue.shift()!
      const d = depth.get(current) ?? 0
      const nextIds = (outgoing.get(current) ?? []).filter((id) => compSet.has(id))
      for (const nextId of nextIds) {
        if (!depth.has(nextId)) {
          depth.set(nextId, d + 1)
          bfsQueue.push(nextId)
        }
      }
      // Also traverse undirected neighbors in case of reverse-only edges.
      for (const neighbor of unplacedAdjacency.get(current) ?? []) {
        if (compSet.has(neighbor) && !depth.has(neighbor)) {
          depth.set(neighbor, d + 1)
          bfsQueue.push(neighbor)
        }
      }
    }

    const columns = new Map<number, string[]>()
    let maxColSize = 0
    for (const id of component) {
      const col = depth.get(id) ?? 0
      const list = columns.get(col)
      if (list !== undefined) list.push(id)
      else columns.set(col, [id])
    }
    const sortedCols = Array.from(columns.keys()).sort((a, b) => a - b)
    for (const col of sortedCols) {
      const colNodes = columns.get(col)!
      colNodes.sort((a, b) => compareNodesAlpha(nodeById.get(a)!, nodeById.get(b)!))
      maxColSize = Math.max(maxColSize, colNodes.length)
      for (let rowIdx = 0; rowIdx < colNodes.length; rowIdx += 1) {
        const docId = colNodes[rowIdx]
        positions[docId] = {
          x: 48 + col * (CARD_WIDTH + GROUP_CARD_GAP_X),
          y: cursorY + rowIdx * (CARD_HEIGHT + GRID_GAP_Y),
        }
        placed.add(docId)
      }
    }

    const componentHeight =
      maxColSize * CARD_HEIGHT + Math.max(0, maxColSize - 1) * GRID_GAP_Y
    cursorY += componentHeight + ROW_GAP_Y
  }

  // 3. Standalone unlinked documents: neat aligned grid below connected sections.
  const standalone = nodes
    .filter((node) => !placed.has(node.document_id))
    .sort(compareNodesAlpha)

  if (standalone.length > 0) {
    if (placed.size > 0) {
      standaloneHeaderY = cursorY + 4
      cursorY += 32
    }
    const cols = Math.min(GRID_COLUMNS, Math.max(1, standalone.length))
    for (let idx = 0; idx < standalone.length; idx += 1) {
      const col = idx % cols
      const row = Math.floor(idx / cols)
      positions[standalone[idx].document_id] = {
        x: 48 + col * (CARD_WIDTH + GRID_GAP_X),
        y: cursorY + row * (CARD_HEIGHT + GRID_GAP_Y),
      }
      placed.add(standalone[idx].document_id)
    }
  }

  const bounds = computeBoundsFromPositions(positions, frames)
  return { positions, frames, standaloneHeaderY, bounds }
}

/**
 * Recomputes version group frames dynamically from current card positions so
 * frames always wrap their cards cleanly even after a user drags a card.
 */
export function computeDynamicGroupFrames(
  nodes: readonly DocumentGraphNode[],
  positions: Record<string, CanvasPoint>,
): CanvasGroupFrame[] {
  const buckets = new Map<string, DocumentGraphNode[]>()
  for (const node of nodes) {
    if (node.version_group_id === null) continue
    if (positions[node.document_id] === undefined) continue
    const list = buckets.get(node.version_group_id)
    if (list !== undefined) list.push(node)
    else buckets.set(node.version_group_id, [node])
  }

  const frames: CanvasGroupFrame[] = []
  for (const [groupId, members] of buckets.entries()) {
    if (members.length < 2) continue
    let minX = Number.POSITIVE_INFINITY
    let minY = Number.POSITIVE_INFINITY
    let maxX = Number.NEGATIVE_INFINITY
    let maxY = Number.NEGATIVE_INFINITY
    for (const member of members) {
      const pos = positions[member.document_id]
      if (pos === undefined) continue
      minX = Math.min(minX, pos.x)
      minY = Math.min(minY, pos.y)
      maxX = Math.max(maxX, pos.x + CARD_WIDTH)
      maxY = Math.max(maxY, pos.y + CARD_HEIGHT)
    }
    if (!Number.isFinite(minX)) continue
    const ordered = [...members].sort(compareGroupMembers)
    const sample = ordered[ordered.length - 1]
    frames.push({
      groupId,
      name: sample.version_group_name ?? sample.filename,
      relationKind: sample.version_relation_kind ?? 'supersedes',
      x: minX - GROUP_PADDING_X,
      y: minY - GROUP_PADDING_TOP,
      width: maxX - minX + GROUP_PADDING_X * 2,
      height: maxY - minY + GROUP_PADDING_TOP + GROUP_PADDING_BOTTOM,
    })
  }
  return frames
}

export function computeBoundsFromPositions(
  positions: Record<string, CanvasPoint>,
  frames: readonly CanvasGroupFrame[] = [],
): CanvasBounds {
  let minX = Number.POSITIVE_INFINITY
  let minY = Number.POSITIVE_INFINITY
  let maxX = Number.NEGATIVE_INFINITY
  let maxY = Number.NEGATIVE_INFINITY

  for (const pos of Object.values(positions)) {
    minX = Math.min(minX, pos.x)
    minY = Math.min(minY, pos.y)
    maxX = Math.max(maxX, pos.x + CARD_WIDTH)
    maxY = Math.max(maxY, pos.y + CARD_HEIGHT)
  }
  for (const frame of frames) {
    minX = Math.min(minX, frame.x)
    minY = Math.min(minY, frame.y)
    maxX = Math.max(maxX, frame.x + frame.width)
    maxY = Math.max(maxY, frame.y + frame.height)
  }

  if (!Number.isFinite(minX)) {
    return { minX: 0, minY: 0, maxX: 0, maxY: 0, width: 0, height: 0 }
  }
  return {
    minX,
    minY,
    maxX,
    maxY,
    width: maxX - minX,
    height: maxY - minY,
  }
}

export function mergeWithSavedPositions(
  base: Record<string, CanvasPoint>,
  saved: Record<string, CanvasPoint>,
): Record<string, CanvasPoint> {
  const merged: Record<string, CanvasPoint> = {}
  for (const [id, point] of Object.entries(base)) {
    merged[id] = saved[id] !== undefined ? { ...saved[id] } : { ...point }
  }
  return merged
}

export function portPoint(rect: CanvasRect, side: PortSide): CanvasPoint {
  switch (side) {
    case 'top':
      return { x: rect.x + rect.width * 0.5, y: rect.y }
    case 'right':
      return { x: rect.x + rect.width, y: rect.y + rect.height * 0.5 }
    case 'bottom':
      return { x: rect.x + rect.width * 0.5, y: rect.y + rect.height }
    case 'left':
      return { x: rect.x, y: rect.y + rect.height * 0.5 }
  }
}

function sideNormal(side: PortSide): CanvasPoint {
  switch (side) {
    case 'top':
      return { x: 0, y: -1 }
    case 'right':
      return { x: 1, y: 0 }
    case 'bottom':
      return { x: 0, y: 1 }
    case 'left':
      return { x: -1, y: 0 }
  }
}

/** Picks clean facing sides between two card rectangles. */
export function chooseBestPorts(source: CanvasRect, target: CanvasRect): [PortSide, PortSide] {
  const scx = source.x + source.width * 0.5
  const scy = source.y + source.height * 0.5
  const tcx = target.x + target.width * 0.5
  const tcy = target.y + target.height * 0.5
  const dx = tcx - scx
  const dy = tcy - scy

  // Prefer horizontal ports unless cards are clearly stacked vertically.
  if (Math.abs(dx) * 0.75 >= Math.abs(dy)) {
    return dx >= 0 ? ['right', 'left'] : ['left', 'right']
  }
  return dy >= 0 ? ['bottom', 'top'] : ['top', 'bottom']
}

function cubicPoint(
  p0: CanvasPoint,
  p1: CanvasPoint,
  p2: CanvasPoint,
  p3: CanvasPoint,
  t: number,
): CanvasPoint {
  const u = 1 - t
  const tt = t * t
  const uu = u * u
  const uuu = uu * u
  const ttt = tt * t
  return {
    x: uuu * p0.x + 3 * uu * t * p1.x + 3 * u * tt * p2.x + ttt * p3.x,
    y: uuu * p0.y + 3 * uu * t * p1.y + 3 * u * tt * p2.y + ttt * p3.y,
  }
}

function cubicTangent(
  p0: CanvasPoint,
  p1: CanvasPoint,
  p2: CanvasPoint,
  p3: CanvasPoint,
  t: number,
): CanvasPoint {
  const u = 1 - t
  return {
    x:
      3 * u * u * (p1.x - p0.x) +
      6 * u * t * (p2.x - p1.x) +
      3 * t * t * (p3.x - p2.x),
    y:
      3 * u * u * (p1.y - p0.y) +
      6 * u * t * (p2.y - p1.y) +
      3 * t * t * (p3.y - p2.y),
  }
}

/**
 * Computes a crisp Excalidraw-style smooth Bezier arrow between two document cards,
 * with automatic parallel-edge separation when multiple arrows share the same pair.
 */
export function computeArrowGeometry(
  source: CanvasRect,
  target: CanvasRect,
  pairIndex = 0,
  pairTotal = 1,
): ArrowGeometry {
  const [sourceSide, targetSide] = chooseBestPorts(source, target)
  const rawStart = portPoint(source, sourceSide)
  const rawEnd = portPoint(target, targetSide)

  const sn = sideNormal(sourceSide)
  const tn = sideNormal(targetSide)

  // Slight perpendicular offset when multiple edges connect the same two cards.
  const centeredSlot = pairTotal > 1 ? pairIndex - (pairTotal - 1) * 0.5 : 0
  const parallelOffset = centeredSlot * 24
  const start: CanvasPoint = {
    x: rawStart.x + sn.x * 2 + (sn.x === 0 ? parallelOffset * 0.35 : 0),
    y: rawStart.y + sn.y * 2 + (sn.y === 0 ? parallelOffset * 0.35 : 0),
  }
  const end: CanvasPoint = {
    x: rawEnd.x + tn.x * 4 + (tn.x === 0 ? parallelOffset * 0.35 : 0),
    y: rawEnd.y + tn.y * 4 + (tn.y === 0 ? parallelOffset * 0.35 : 0),
  }

  const dist = Math.hypot(end.x - start.x, end.y - start.y)
  const handle = Math.max(36, Math.min(140, dist * 0.38))

  // Add subtle arch for parallel edges so labels never collide.
  const archX = sn.y !== 0 ? parallelOffset * 1.15 : 0
  const archY = sn.x !== 0 ? parallelOffset * 1.15 : 0

  const cp1: CanvasPoint = {
    x: start.x + sn.x * handle + archX,
    y: start.y + sn.y * handle + archY,
  }
  const cp2: CanvasPoint = {
    x: end.x + tn.x * handle + archX,
    y: end.y + tn.y * handle + archY,
  }

  const path = `M ${start.x.toFixed(1)} ${start.y.toFixed(1)} C ${cp1.x.toFixed(1)} ${cp1.y.toFixed(1)}, ${cp2.x.toFixed(1)} ${cp2.y.toFixed(1)}, ${end.x.toFixed(1)} ${end.y.toFixed(1)}`
  const mid = cubicPoint(start, cp1, cp2, end, 0.5)
  const tangent = cubicTangent(start, cp1, cp2, end, 0.98)
  const fallbackDx = end.x - start.x
  const fallbackDy = end.y - start.y
  const tx = Math.hypot(tangent.x, tangent.y) > 1e-4 ? tangent.x : fallbackDx
  const ty = Math.hypot(tangent.x, tangent.y) > 1e-4 ? tangent.y : fallbackDy
  const tipAngleDeg = (Math.atan2(ty, tx) * 180) / Math.PI

  return {
    path,
    start,
    end,
    mid,
    tipAngleDeg,
    sourceSide,
    targetSide,
  }
}

/**
 * Computes a live rubber-band arrow from a source card (or specific port) to
 * either a snapped target card or the live pointer world position.
 */
export function computeDraftArrowGeometry(
  source: CanvasRect,
  pointerWorld: CanvasPoint,
  explicitSourceSide: PortSide | null,
  snappedTarget: CanvasRect | null,
): ArrowGeometry {
  if (snappedTarget !== null) {
    return computeArrowGeometry(source, snappedTarget)
  }

  const scx = source.x + source.width * 0.5
  const scy = source.y + source.height * 0.5
  const dx = pointerWorld.x - scx
  const dy = pointerWorld.y - scy

  const sourceSide: PortSide =
    explicitSourceSide ??
    (Math.abs(dx) * 0.75 >= Math.abs(dy)
      ? dx >= 0
        ? 'right'
        : 'left'
      : dy >= 0
        ? 'bottom'
        : 'top')

  const start = portPoint(source, sourceSide)
  const sn = sideNormal(sourceSide)
  const end = pointerWorld
  const dist = Math.hypot(end.x - start.x, end.y - start.y)
  const handle = Math.max(28, Math.min(120, dist * 0.35))

  const cp1: CanvasPoint = { x: start.x + sn.x * handle, y: start.y + sn.y * handle }
  const cp2: CanvasPoint = {
    x: end.x - (end.x - start.x) * 0.25,
    y: end.y - (end.y - start.y) * 0.25,
  }

  const path = `M ${start.x.toFixed(1)} ${start.y.toFixed(1)} C ${cp1.x.toFixed(1)} ${cp1.y.toFixed(1)}, ${cp2.x.toFixed(1)} ${cp2.y.toFixed(1)}, ${end.x.toFixed(1)} ${end.y.toFixed(1)}`
  const mid = cubicPoint(start, cp1, cp2, end, 0.5)
  const tangent = cubicTangent(start, cp1, cp2, end, 0.98)
  const tx = Math.hypot(tangent.x, tangent.y) > 1e-4 ? tangent.x : end.x - start.x
  const ty = Math.hypot(tangent.x, tangent.y) > 1e-4 ? tangent.y : end.y - start.y
  const tipAngleDeg = (Math.atan2(ty, tx) * 180) / Math.PI

  return {
    path,
    start,
    end,
    mid,
    tipAngleDeg,
    sourceSide,
    targetSide: 'left',
  }
}

export interface CanvasDocumentTypeOption {
  key: string
  label: string
  count: number
}

/** Normalizes a document category into a stable grouping key. */
export function normalizeDocCategory(category: string | null | undefined): string {
  if (category === null || category === undefined) return 'uncategorized'
  const normalized = category.trim().toLowerCase()
  return normalized === '' ? 'uncategorized' : normalized
}

/** Buckets graph nodes by document category, ordered by count then label. */
export function collectDocumentCategories(
  nodes: readonly DocumentGraphNode[],
): CanvasDocumentTypeOption[] {
  const counts = new Map<string, number>()
  for (const node of nodes) {
    const key = normalizeDocCategory(node.doc_category)
    counts.set(key, (counts.get(key) ?? 0) + 1)
  }

  const options: CanvasDocumentTypeOption[] = []
  for (const [key, count] of counts.entries()) {
    let label: string
    if (key === 'uncategorized') {
      label = 'Uncategorized'
    } else {
      const resolved = docCategoryLabel(key).trim()
      label = resolved === '' ? key.replaceAll('_', ' ') : resolved
    }
    options.push({ key, label, count })
  }

  return options.sort((a, b) => {
    if (b.count !== a.count) return b.count - a.count
    const aUncat = a.key === 'uncategorized'
    const bUncat = b.key === 'uncategorized'
    if (aUncat !== bUncat) return aUncat ? 1 : -1
    return a.label.localeCompare(b.label, undefined, { sensitivity: 'base' })
  })
}

/** Buckets graph nodes by uppercase file type, ordered by count then label. */
export function collectDocumentFileTypes(
  nodes: readonly DocumentGraphNode[],
  mediaTypeById?: ReadonlyMap<string, string>,
): CanvasDocumentTypeOption[] {
  const counts = new Map<string, number>()
  for (const node of nodes) {
    const mediaType = mediaTypeById?.get(node.document_id) ?? ''
    const key = documentType(node.filename, mediaType).toUpperCase()
    counts.set(key, (counts.get(key) ?? 0) + 1)
  }

  const options: CanvasDocumentTypeOption[] = []
  for (const [key, count] of counts.entries()) {
    options.push({ key, label: key, count })
  }

  return options.sort((a, b) => {
    if (b.count !== a.count) return b.count - a.count
    return a.label.localeCompare(b.label, undefined, { sensitivity: 'base' })
  })
}

/** Keeps only allowed nodes plus edges whose source and target are both allowed. */
export function filterCanvasGraph(
  nodes: readonly DocumentGraphNode[],
  edges: readonly DocumentGraphEdge[],
  allowedIds: ReadonlySet<string>,
): { nodes: DocumentGraphNode[]; edges: DocumentGraphEdge[] } {
  const filteredNodes = nodes.filter((node) => allowedIds.has(node.document_id))
  const filteredEdges = edges.filter(
    (edge) =>
      allowedIds.has(edge.source_document_id) && allowedIds.has(edge.target_document_id),
  )
  return { nodes: filteredNodes, edges: filteredEdges }
}

/** Returns ids of cards intersecting the padded viewport, for render culling. */
export function computeVisibleNodeIds(
  positions: Record<string, CanvasPoint>,
  camera: CanvasCamera,
  viewportWidth: number,
  viewportHeight: number,
  padScreenPx = 320,
): ReadonlySet<string> {
  if (viewportWidth <= 0 || viewportHeight <= 0 || camera.zoom <= 0) {
    return new Set(Object.keys(positions))
  }

  const topLeft = screenToCanvas(-padScreenPx, -padScreenPx, camera)
  const bottomRight = screenToCanvas(
    viewportWidth + padScreenPx,
    viewportHeight + padScreenPx,
    camera,
  )
  const minX = Math.min(topLeft.x, bottomRight.x)
  const maxX = Math.max(topLeft.x, bottomRight.x)
  const minY = Math.min(topLeft.y, bottomRight.y)
  const maxY = Math.max(topLeft.y, bottomRight.y)

  const visible = new Set<string>()
  for (const [id, pos] of Object.entries(positions)) {
    if (
      pos.x <= maxX &&
      pos.x + CARD_WIDTH >= minX &&
      pos.y <= maxY &&
      pos.y + CARD_HEIGHT >= minY
    ) {
      visible.add(id)
    }
  }
  return visible
}

export function screenToCanvas(
  localX: number,
  localY: number,
  camera: CanvasCamera,
): CanvasPoint {
  const zoom = camera.zoom > 0 ? camera.zoom : 1
  return {
    x: (localX - camera.x) / zoom,
    y: (localY - camera.y) / zoom,
  }
}

export function canvasToScreen(
  worldX: number,
  worldY: number,
  camera: CanvasCamera,
): CanvasPoint {
  return {
    x: worldX * camera.zoom + camera.x,
    y: worldY * camera.zoom + camera.y,
  }
}

export function computeFitCamera(
  bounds: CanvasBounds,
  viewportWidth: number,
  viewportHeight: number,
  paddingTop = 104,
  paddingX = 56,
  paddingBottom = 72,
): CanvasCamera {
  if (bounds.width <= 0 || bounds.height <= 0 || viewportWidth <= 0 || viewportHeight <= 0) {
    return { x: 0, y: 0, zoom: 1 }
  }
  const usableW = Math.max(120, viewportWidth - paddingX * 2)
  const usableH = Math.max(120, viewportHeight - paddingTop - paddingBottom)
  const rawZoom = Math.min(usableW / bounds.width, usableH / bounds.height)
  const zoom = Math.max(0.35, Math.min(1.05, rawZoom))
  const contentW = bounds.width * zoom
  const contentH = bounds.height * zoom
  const x = paddingX + (usableW - contentW) * 0.5 - bounds.minX * zoom
  const y = paddingTop + (usableH - contentH) * 0.5 - bounds.minY * zoom
  return { x, y, zoom }
}

/** Finds a card containing `(worldX, worldY)` with optional hit padding (e.g. magnetic snap). */
export function hitTestCard(
  positions: Record<string, CanvasPoint>,
  worldX: number,
  worldY: number,
  excludeId?: string | null,
  pad = 0,
): string | null {
  for (const [id, pos] of Object.entries(positions)) {
    if (id === excludeId) continue
    if (
      worldX >= pos.x - pad &&
      worldX <= pos.x + CARD_WIDTH + pad &&
      worldY >= pos.y - pad &&
      worldY <= pos.y + CARD_HEIGHT + pad
    ) {
      return id
    }
  }
  return null
}
