import { describe, expect, it } from 'vitest'
import type { DocumentUpload, DocumentVersionSignal } from '../types'
import {
  findGroupIdForDocument,
  groupDocumentsByVersion,
  type DocumentSortKey,
} from './documentGrouping'

function makeDocument(
  id: string,
  overrides: Partial<DocumentUpload> = {},
): DocumentUpload {
  return {
    id,
    workspace_id: 'ws-1',
    original_filename: `${id}.pdf`,
    detected_media_type: 'application/pdf',
    size_bytes: 1000,
    sha256: `sha-${id}`,
    status: 'ready',
    created_by_user_id: 'u-1',
    created_at: '2026-01-01T00:00:00Z',
    duplicate: false,
    row_count: 0,
    ...overrides,
  }
}

function makeVersion(
  groupId: string,
  versionRank: number,
  overrides: Partial<DocumentVersionSignal> = {},
): DocumentVersionSignal {
  return {
    group_id: groupId,
    group_name: 'Contract',
    relation_kind: 'supersedes',
    version_rank: versionRank,
    version_count: 4,
    is_latest: versionRank === 4,
    is_superseded: versionRank !== 4,
    latest_document_id: 'v4',
    latest_filename: 'v4.pdf',
    latest_period_label: null,
    version_note: null,
    ...overrides,
  }
}

function versionedDocument(
  id: string,
  groupId: string,
  versionRank: number,
  overrides: Partial<DocumentUpload> = {},
  versionOverrides: Partial<DocumentVersionSignal> = {},
): DocumentUpload {
  return makeDocument(id, {
    ...overrides,
    version: makeVersion(groupId, versionRank, versionOverrides),
  })
}

function olderIds(group: { olderVersions: DocumentUpload[] }): string[] {
  return group.olderVersions.map((document) => document.id)
}

describe('groupDocumentsByVersion', () => {
  it('leaves documents without a version signal standalone in input order', () => {
    const documents = [
      makeDocument('a'),
      makeDocument('b'),
      makeDocument('c', { version: null }),
    ]

    const groups = groupDocumentsByVersion(documents, null, 'asc')

    expect(groups).toHaveLength(3)
    expect(groups.map((group) => group.key)).toEqual(['doc:a', 'doc:b', 'doc:c'])
    for (const group of groups) {
      expect(group.groupId).toBeNull()
      expect(group.relationKind).toBeNull()
      expect(group.olderVersions).toEqual([])
      expect(group.hasActiveOrFailedChild).toBe(false)
      expect(group.childPendingSuggestions).toBe(0)
    }
  })

  it('places the latest supersedes version as primary with older versions newest-to-oldest', () => {
    // Backend order is newest-first, and is_latest is the last member here so
    // the grouping (not the input order) has to pick the primary.
    const documents = [
      versionedDocument('v4', 'g-1', 4, { created_at: '2026-04-01T00:00:00Z' }),
      versionedDocument('v3', 'g-1', 3, { created_at: '2026-03-01T00:00:00Z' }),
      versionedDocument('v2', 'g-1', 2, { created_at: '2026-02-01T00:00:00Z' }),
      versionedDocument('v1', 'g-1', 1, { created_at: '2026-01-01T00:00:00Z' }),
    ]

    const groups = groupDocumentsByVersion(documents, null, 'asc')

    expect(groups).toHaveLength(1)
    expect(groups[0].key).toBe('group:g-1')
    expect(groups[0].groupId).toBe('g-1')
    expect(groups[0].relationKind).toBe('supersedes')
    expect(groups[0].primary.id).toBe('v4')
    expect(olderIds(groups[0])).toEqual(['v3', 'v2', 'v1'])
  })

  it('promotes the highest remaining rank when the latest document is filtered out', () => {
    const documents = [
      versionedDocument('v3', 'g-1', 3),
      versionedDocument('v2', 'g-1', 2),
      versionedDocument('v1', 'g-1', 1),
    ]

    const groups = groupDocumentsByVersion(documents, null, 'asc')

    expect(groups).toHaveLength(1)
    expect(groups[0].primary.id).toBe('v3')
    expect(olderIds(groups[0])).toEqual(['v2', 'v1'])
  })

  it('treats a lone survivor of a group as standalone so no empty dropdown renders', () => {
    const documents = [
      makeDocument('other'),
      versionedDocument('v4', 'g-1', 4),
    ]

    const groups = groupDocumentsByVersion(documents, null, 'asc')

    expect(groups).toHaveLength(2)
    const lone = groups[1]
    expect(lone.key).toBe('doc:v4')
    expect(lone.groupId).toBeNull()
    expect(lone.relationKind).toBeNull()
    expect(lone.primary.id).toBe('v4')
    expect(lone.olderVersions).toEqual([])
    expect(lone.hasActiveOrFailedChild).toBe(false)
    expect(lone.childPendingSuggestions).toBe(0)
  })

  it('keeps a group at the earliest input position and flags periodic_series children', () => {
    const documents = [
      makeDocument('standalone'),
      versionedDocument(
        'p3',
        'series-1',
        3,
        { status: 'extracting', pending_version_suggestions: 2 },
        { relation_kind: 'periodic_series', is_latest: true },
      ),
      versionedDocument(
        'p2',
        'series-1',
        2,
        { status: 'failed', pending_version_suggestions: 1 },
        { relation_kind: 'periodic_series' },
      ),
      versionedDocument(
        'p1',
        'series-1',
        1,
        { status: 'ready', pending_version_suggestions: 3 },
        { relation_kind: 'periodic_series' },
      ),
      makeDocument('tail'),
    ]

    const groups = groupDocumentsByVersion(documents, null, 'asc')

    expect(groups.map((group) => group.key)).toEqual([
      'doc:standalone',
      'group:series-1',
      'doc:tail',
    ])
    const group = groups[1]
    expect(group.relationKind).toBe('periodic_series')
    expect(group.primary.id).toBe('p3')
    expect(olderIds(group)).toEqual(['p2', 'p1'])
    expect(group.hasActiveOrFailedChild).toBe(true)
    expect(group.childPendingSuggestions).toBe(4)
  })

  it('reports no active/failed children when older versions are ready', () => {
    const documents = [
      versionedDocument('v2', 'g-1', 2),
      versionedDocument('v1', 'g-1', 1),
    ]

    const groups = groupDocumentsByVersion(documents, null, 'asc')

    expect(groups[0].hasActiveOrFailedChild).toBe(false)
  })

  describe('sorting top-level rows', () => {
    function buildDocuments(): DocumentUpload[] {
      // Group A (2 docs, primary a-latest), Group B (2 docs, primary b-latest),
      // then one standalone doc.
      return [
        makeDocument('solo', {
          original_filename: 'solo.pdf',
          size_bytes: 500,
          status: 'ready',
          created_at: '2026-02-01T00:00:00Z',
        }),
        versionedDocument('b-latest', 'g-b', 2, {
          original_filename: 'bravo.pdf',
          size_bytes: 2000,
          status: 'ready',
          created_at: '2026-03-01T00:00:00Z',
        }),
        versionedDocument('b-old', 'g-b', 1, {
          original_filename: 'bravo-old.pdf',
          size_bytes: 10,
          status: 'ready',
          created_at: '2026-01-01T00:00:00Z',
        }),
        versionedDocument('a-latest', 'g-a', 2, {
          original_filename: 'alpha.pdf',
          size_bytes: 9000,
          status: 'failed',
          created_at: '2026-01-15T00:00:00Z',
        }),
        versionedDocument('a-old', 'g-a', 1, {
          original_filename: 'alpha-old.pdf',
          size_bytes: 9000,
          status: 'ready',
          created_at: '2025-12-01T00:00:00Z',
        }),
      ]
    }

    function keys(sortKey: DocumentSortKey, sortDir: 'asc' | 'desc'): string[] {
      return groupDocumentsByVersion(buildDocuments(), sortKey, sortDir).map(
        (group) => group.primary.id,
      )
    }

    it('sorts by name in both directions', () => {
      expect(keys('name', 'asc')).toEqual(['a-latest', 'b-latest', 'solo'])
      expect(keys('name', 'desc')).toEqual(['solo', 'b-latest', 'a-latest'])
    })

    it('sorts by size in both directions', () => {
      expect(keys('size', 'asc')).toEqual(['solo', 'b-latest', 'a-latest'])
      expect(keys('size', 'desc')).toEqual(['a-latest', 'b-latest', 'solo'])
    })

    it('sorts by updated date in both directions', () => {
      expect(keys('updated', 'asc')).toEqual(['a-latest', 'solo', 'b-latest'])
      expect(keys('updated', 'desc')).toEqual(['b-latest', 'solo', 'a-latest'])
    })

    it('sorts by state in both directions', () => {
      // Both remaining rows are `ready`, so the input order decides the tie.
      expect(keys('state', 'asc')).toEqual(['a-latest', 'solo', 'b-latest'])
      expect(keys('state', 'desc')).toEqual(['solo', 'b-latest', 'a-latest'])
    })

    it('never reorders children when sorting the top level', () => {
      const groups = groupDocumentsByVersion(buildDocuments(), 'name', 'desc')
      const groupA = groups.find((group) => group.groupId === 'g-a')
      const groupB = groups.find((group) => group.groupId === 'g-b')

      expect(groupA?.primary.id).toBe('a-latest')
      expect(groupA === undefined ? [] : olderIds(groupA)).toEqual(['a-old'])
      expect(groupB?.primary.id).toBe('b-latest')
      expect(groupB === undefined ? [] : olderIds(groupB)).toEqual(['b-old'])
    })
  })
})

describe('findGroupIdForDocument', () => {
  function buildGroups() {
    return groupDocumentsByVersion(
      [
        makeDocument('solo'),
        versionedDocument('v2', 'g-1', 2),
        versionedDocument('v1', 'g-1', 1),
        versionedDocument('lonely', 'g-2', 1),
      ],
      null,
      'asc',
    )
  }

  it('returns the group id for an older version', () => {
    expect(findGroupIdForDocument(buildGroups(), 'v1')).toBe('g-1')
  })

  it('returns null for the group primary', () => {
    expect(findGroupIdForDocument(buildGroups(), 'v2')).toBeNull()
  })

  it('returns null for standalone documents, missing documents and null ids', () => {
    const groups = buildGroups()
    expect(findGroupIdForDocument(groups, 'solo')).toBeNull()
    expect(findGroupIdForDocument(groups, 'lonely')).toBeNull()
    expect(findGroupIdForDocument(groups, 'nope')).toBeNull()
    expect(findGroupIdForDocument(groups, null)).toBeNull()
    expect(findGroupIdForDocument(groups, undefined)).toBeNull()
  })
})
