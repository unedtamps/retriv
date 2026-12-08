import { afterEach, describe, expect, it, vi } from 'vitest'
import type { DocumentUpload } from '../types'
import { cachedDocument, clearDocumentCache, loadDocument } from './documentCache'

function makeDocument(id: string, sha256: string, sizeBytes: number): DocumentUpload {
  return {
    id,
    workspace_id: 'ws-1',
    original_filename: `${id}.pdf`,
    detected_media_type: 'application/pdf',
    size_bytes: sizeBytes,
    sha256,
    status: 'ready',
    created_by_user_id: 'u-1',
    created_at: '2026-01-01T00:00:00Z',
    duplicate: false,
    row_count: 0,
  }
}

function fakeBlobWithSize(size: number): Blob {
  const blob = new Blob(['x'], { type: 'application/pdf' })
  Object.defineProperty(blob, 'size', { value: size })
  return blob
}

afterEach(() => {
  clearDocumentCache()
  vi.restoreAllMocks()
})

describe('documentCache', () => {
  it('does not immediately revoke the object URL for a document larger than 64 MB', async () => {
    let counter = 0
    vi.spyOn(URL, 'createObjectURL').mockImplementation(() => `blob:test-${++counter}`)
    const revokeSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})

    const hugeDoc = makeDocument('huge', 'sha-huge', 70 * 1024 * 1024)
    const loaded = await loadDocument(hugeDoc, async () => fakeBlobWithSize(70 * 1024 * 1024))

    expect(loaded.url).toBe('blob:test-1')
    expect(revokeSpy).not.toHaveBeenCalledWith('blob:test-1')
    expect(cachedDocument(hugeDoc)?.url).toBe('blob:test-1')

    const smallDoc = makeDocument('small', 'sha-small', 1024)
    const next = await loadDocument(smallDoc, async () => fakeBlobWithSize(1024))

    expect(next.url).toBe('blob:test-2')
    expect(revokeSpy).toHaveBeenCalledWith('blob:test-1')
    expect(revokeSpy).not.toHaveBeenCalledWith('blob:test-2')
  })
})
