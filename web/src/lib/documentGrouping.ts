import type { DocumentUpload, VersionRelationKind } from '../types'
import { isActiveStatus, isFailedStatus } from './visuals'

export type DocumentSortKey = 'name' | 'size' | 'updated' | 'state'

export interface DocumentDisplayGroup {
  /** Unique row key: `group:${groupId}` for multi-doc groups, `doc:${primary.id}` for standalone. */
  key: string
  /** Non-null only when 2+ documents in the current list share this version group. */
  groupId: string | null
  /** Relation kind of the group when grouped. */
  relationKind: VersionRelationKind | null
  /** The top/representative document (latest version for groups, or the sole document). */
  primary: DocumentUpload
  /** Older/other versions in this group, ordered newest-to-oldest (highest version_rank first). */
  olderVersions: DocumentUpload[]
  /** Whether any hidden older version is failed or actively processing. */
  hasActiveOrFailedChild: boolean
  /** Sum of pending_version_suggestions across older versions. */
  childPendingSuggestions: number
}

/**
 * Newest-to-oldest ordering for members of one version group.
 *
 * `is_latest` wins over `version_rank` because the backend marks exactly one
 * member as latest; the rank then breaks ties for the remaining versions and
 * `created_at` covers groups whose ranks are still being derived.
 */
function compareGroupMembers(left: DocumentUpload, right: DocumentUpload): number {
  const leftLatest = left.version?.is_latest === true ? 1 : 0
  const rightLatest = right.version?.is_latest === true ? 1 : 0
  if (leftLatest !== rightLatest) return rightLatest - leftLatest

  const leftRank = left.version?.version_rank ?? 0
  const rightRank = right.version?.version_rank ?? 0
  if (leftRank !== rightRank) return rightRank - leftRank

  const byCreated = right.created_at.localeCompare(left.created_at)
  if (byCreated !== 0) return byCreated

  return left.id.localeCompare(right.id)
}

function comparePrimaries(
  left: DocumentUpload,
  right: DocumentUpload,
  sortKey: DocumentSortKey,
  dir: number,
): number {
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
}

function standaloneGroup(document: DocumentUpload): DocumentDisplayGroup {
  return {
    key: `doc:${document.id}`,
    groupId: null,
    relationKind: null,
    primary: document,
    olderVersions: [],
    hasActiveOrFailedChild: false,
    childPendingSuggestions: 0,
  }
}

function groupedEntry(groupId: string, members: DocumentUpload[]): DocumentDisplayGroup {
  const ordered = [...members].sort(compareGroupMembers)
  const primary = ordered[0]
  const olderVersions = ordered.slice(1)

  let childPendingSuggestions = 0
  for (const document of olderVersions) {
    childPendingSuggestions += document.pending_version_suggestions ?? 0
  }

  return {
    key: `group:${groupId}`,
    groupId,
    relationKind: primary.version?.relation_kind ?? null,
    primary,
    olderVersions,
    hasActiveOrFailedChild: olderVersions.some(
      (document) => isActiveStatus(document.status) || isFailedStatus(document.status),
    ),
    childPendingSuggestions,
  }
}

export function groupDocumentsByVersion(
  documents: DocumentUpload[],
  sortKey: DocumentSortKey | null,
  sortDir: 'asc' | 'desc',
): DocumentDisplayGroup[] {
  const membersByGroup = new Map<string, DocumentUpload[]>()
  for (const document of documents) {
    const groupId = document.version?.group_id
    if (groupId === null || groupId === undefined || groupId === '') continue
    const members = membersByGroup.get(groupId)
    if (members === undefined) {
      membersByGroup.set(groupId, [document])
    } else {
      members.push(document)
    }
  }

  // A group only earns a dropdown when 2+ of its members survive filtering, so
  // search, `Hide superseded` or a status filter never leaves an empty child list.
  const displayGroups: DocumentDisplayGroup[] = []
  const emittedGroups = new Set<string>()

  for (const document of documents) {
    const groupId = document.version?.group_id
    if (groupId === null || groupId === undefined || groupId === '') {
      displayGroups.push(standaloneGroup(document))
      continue
    }

    const members = membersByGroup.get(groupId) ?? [document]
    if (members.length < 2) {
      displayGroups.push(standaloneGroup(document))
      continue
    }

    // Place the group at the earliest input index of any member so a
    // newest-first backend response keeps the row where its latest file sat.
    if (emittedGroups.has(groupId)) continue
    emittedGroups.add(groupId)
    displayGroups.push(groupedEntry(groupId, members))
  }

  if (sortKey === null) return displayGroups

  const dir = sortDir === 'asc' ? 1 : -1
  return displayGroups.sort((left, right) =>
    comparePrimaries(left.primary, right.primary, sortKey, dir),
  )
}

export function findGroupIdForDocument(
  groups: DocumentDisplayGroup[],
  documentId: string | null | undefined,
): string | null {
  if (documentId === null || documentId === undefined) return null
  for (const group of groups) {
    if (group.groupId === null) continue
    if (group.olderVersions.some((document) => document.id === documentId)) {
      return group.groupId
    }
  }
  return null
}
