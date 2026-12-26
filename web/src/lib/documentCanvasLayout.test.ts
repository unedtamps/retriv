import { describe, expect, it } from 'vitest'
import type { DocumentGraphEdge, DocumentGraphNode } from '../types'
import {
  CARD_HEIGHT,
  CARD_WIDTH,
  canvasToScreen,
  chooseBestPorts,
  computeArrowGeometry,
  computeCanvasLayout,
  computeDraftArrowGeometry,
  computeDynamicGroupFrames,
  computeFitCamera,
  hitTestCard,
  mergeWithSavedPositions,
  screenToCanvas,
} from './documentCanvasLayout'

function makeNode(id: string, filename: string, patch: Partial<DocumentGraphNode> = {}): DocumentGraphNode {
  return {
    document_id: id,
    filename,
    title: null,
    doc_category: 'contract',
    doc_subtype: null,
    period_label: null,
    effective_date: null,
    status: 'ready',
    primary_entity: 'Acme Corp',
    version_group_id: null,
    version_group_name: null,
    version_relation_kind: null,
    version_rank: null,
    version_count: null,
    is_latest: null,
    is_superseded: false,
    ...patch,
  }
}

function makeEdge(
  id: string,
  source: string,
  target: string,
  patch: Partial<DocumentGraphEdge> = {},
): DocumentGraphEdge {
  return {
    id,
    kind: 'relation',
    source_document_id: source,
    target_document_id: target,
    relation_type: 'AMENDS',
    confidence: 1,
    label: null,
    group_id: null,
    relation_id: id,
    suggestion_id: null,
    suggested_relation: null,
    reasons: [],
    ...patch,
  }
}

function rectsOverlap(
  a: { x: number; y: number },
  b: { x: number; y: number },
): boolean {
  return (
    a.x < b.x + CARD_WIDTH &&
    a.x + CARD_WIDTH > b.x &&
    a.y < b.y + CARD_HEIGHT &&
    a.y + CARD_HEIGHT > b.y
  )
}

describe('computeCanvasLayout', () => {
  it('handles empty workspaces cleanly', () => {
    const result = computeCanvasLayout([], [])
    expect(result.positions).toEqual({})
    expect(result.frames).toEqual([])
    expect(result.standaloneHeaderY).toBeNull()
  })

  it('lays out version groups left-to-right by rank inside a labeled group frame', () => {
    const nodes = [
      makeNode('v3', 'Policy_v3.pdf', {
        version_group_id: 'grp-1',
        version_group_name: 'Leave Policy',
        version_relation_kind: 'supersedes',
        version_rank: 3,
        version_count: 3,
        is_latest: true,
      }),
      makeNode('v1', 'Policy_v1.pdf', {
        version_group_id: 'grp-1',
        version_group_name: 'Leave Policy',
        version_relation_kind: 'supersedes',
        version_rank: 1,
        version_count: 3,
        is_superseded: true,
      }),
      makeNode('v2', 'Policy_v2.pdf', {
        version_group_id: 'grp-1',
        version_group_name: 'Leave Policy',
        version_relation_kind: 'supersedes',
        version_rank: 2,
        version_count: 3,
        is_superseded: true,
      }),
      makeNode('solo-a', 'Standalone_A.pdf'),
      makeNode('solo-b', 'Standalone_B.pdf'),
    ]
    const layout = computeCanvasLayout(nodes, [])

    expect(layout.frames).toHaveLength(1)
    expect(layout.frames[0].name).toBe('Leave Policy')
    expect(layout.positions.v1.x).toBeLessThan(layout.positions.v2.x)
    expect(layout.positions.v2.x).toBeLessThan(layout.positions.v3.x)
    expect(layout.positions.v1.y).toBe(layout.positions.v2.y)
    expect(layout.positions.v2.y).toBe(layout.positions.v3.y)

    // Standalone cards sit below the version group frame.
    expect(layout.standaloneHeaderY).not.toBeNull()
    expect(layout.positions['solo-a'].y).toBeGreaterThan(layout.frames[0].y + layout.frames[0].height)

    // Zero overlaps across all placed cards.
    const entries = Object.values(layout.positions)
    for (let i = 0; i < entries.length; i += 1) {
      for (let j = i + 1; j < entries.length; j += 1) {
        expect(rectsOverlap(entries[i], entries[j])).toBe(false)
      }
    }
  })

  it('arranges non-version connected components into clean columns without overlaps', () => {
    const nodes = [
      makeNode('a', 'Contract.pdf'),
      makeNode('b', 'Amendment_1.pdf'),
      makeNode('c', 'Exhibit_A.pdf'),
      makeNode('d', 'Other.pdf'),
    ]
    const edges = [
      makeEdge('e1', 'b', 'a', { relation_type: 'AMENDS' }),
      makeEdge('e2', 'c', 'a', { relation_type: 'EXHIBITS_OF' }),
    ]
    const layout = computeCanvasLayout(nodes, edges)

    expect(layout.positions.b.x).toBeLessThan(layout.positions.a.x)
    expect(layout.positions.c.x).toBeLessThan(layout.positions.a.x)
    expect(layout.positions.b.y).not.toBe(layout.positions.c.y)
    expect(layout.positions.d.y).toBeGreaterThan(Math.max(layout.positions.b.y, layout.positions.c.y))

    const entries = Object.values(layout.positions)
    for (let i = 0; i < entries.length; i += 1) {
      for (let j = i + 1; j < entries.length; j += 1) {
        expect(rectsOverlap(entries[i], entries[j])).toBe(false)
      }
    }
  })

  it('recomputes dynamic group frames after a card is dragged', () => {
    const nodes = [
      makeNode('v1', 'v1.pdf', { version_group_id: 'g1', version_group_name: 'Spec', version_rank: 1 }),
      makeNode('v2', 'v2.pdf', { version_group_id: 'g1', version_group_name: 'Spec', version_rank: 2 }),
    ]
    const frames = computeDynamicGroupFrames(nodes, {
      v1: { x: 100, y: 100 },
      v2: { x: 520, y: 240 },
    })
    expect(frames).toHaveLength(1)
    expect(frames[0].x).toBeLessThan(100)
    expect(frames[0].x + frames[0].width).toBeGreaterThan(520 + CARD_WIDTH)
    expect(frames[0].y + frames[0].height).toBeGreaterThan(240 + CARD_HEIGHT)
  })
})

describe('arrow routing and camera math', () => {
  it('chooses facing ports based on relative card placement', () => {
    const left = { x: 0, y: 0, width: CARD_WIDTH, height: CARD_HEIGHT }
    const right = { x: 400, y: 10, width: CARD_WIDTH, height: CARD_HEIGHT }
    const below = { x: 0, y: 260, width: CARD_WIDTH, height: CARD_HEIGHT }

    expect(chooseBestPorts(left, right)).toEqual(['right', 'left'])
    expect(chooseBestPorts(right, left)).toEqual(['left', 'right'])
    expect(chooseBestPorts(left, below)).toEqual(['bottom', 'top'])
    expect(chooseBestPorts(below, left)).toEqual(['top', 'bottom'])
  })

  it('separates parallel arrows between the same pair of cards', () => {
    const a = { x: 0, y: 0, width: CARD_WIDTH, height: CARD_HEIGHT }
    const b = { x: 360, y: 0, width: CARD_WIDTH, height: CARD_HEIGHT }
    const first = computeArrowGeometry(a, b, 0, 2)
    const second = computeArrowGeometry(a, b, 1, 2)

    expect(first.path).toContain('M ')
    expect(first.mid.y).not.toBeCloseTo(second.mid.y, 1)
  })

  it('computes live draft arrow to pointer or snapped target', () => {
    const a = { x: 0, y: 0, width: CARD_WIDTH, height: CARD_HEIGHT }
    const b = { x: 340, y: 20, width: CARD_WIDTH, height: CARD_HEIGHT }
    const free = computeDraftArrowGeometry(a, { x: 260, y: 180 }, 'right', null)
    const snapped = computeDraftArrowGeometry(a, { x: 360, y: 40 }, 'right', b)

    expect(free.end).toEqual({ x: 260, y: 180 })
    expect(snapped.targetSide).toBe('left')
  })

  it('round-trips screen/canvas transforms, fits bounds, merges saved positions, and hit-tests cards', () => {
    const camera = computeFitCamera(
      { minX: 48, minY: 48, maxX: 900, maxY: 500, width: 852, height: 452 },
      1000,
      640,
    )
    expect(camera.zoom).toBeGreaterThan(0.35)
    expect(camera.zoom).toBeLessThanOrEqual(1.05)

    const world = screenToCanvas(420, 310, camera)
    const back = canvasToScreen(world.x, world.y, camera)
    expect(back.x).toBeCloseTo(420, 5)
    expect(back.y).toBeCloseTo(310, 5)

    const merged = mergeWithSavedPositions(
      { a: { x: 0, y: 0 }, b: { x: 300, y: 0 } },
      { a: { x: 40, y: 50 }, stale: { x: 999, y: 999 } },
    )
    expect(merged).toEqual({ a: { x: 40, y: 50 }, b: { x: 300, y: 0 } })
    expect(hitTestCard(merged, 60, 70)).toBe('a')
    expect(hitTestCard(merged, 60, 70, 'a')).toBeNull()
  })
})
