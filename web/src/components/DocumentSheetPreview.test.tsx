import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import * as XLSX from 'xlsx'
import { api } from '../api'
import { clearDocumentCache } from '../lib/documentCache'
import { cachedSheetMarkup, clearSheetMarkupCache } from '../lib/sheetPreview'
import type { DocumentUpload, Workspace } from '../types'
import { DocumentSheetPreview } from './DocumentSheetPreview'

function makeMultiSheetWorkbook(): Blob {
  const workbook = XLSX.utils.book_new()
  XLSX.utils.book_append_sheet(
    workbook,
    XLSX.utils.aoa_to_sheet([
      ['Metric', 'Value'],
      ['Revenue-Alpha', 1200],
    ]),
    'Revenue',
  )
  XLSX.utils.book_append_sheet(
    workbook,
    XLSX.utils.aoa_to_sheet([
      ['Category', 'Spend'],
      ['Costs-Beta', 450],
    ]),
    'Costs',
  )
  const out = XLSX.write(workbook, { type: 'array', bookType: 'xlsx' }) as ArrayBuffer
  return new Blob([out], {
    type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  })
}

const WORKSPACE: Workspace = {
  id: 'ws-1',
  name: 'Finance',
  slug: 'finance',
  description: null,
  created_at: '2026-01-01T00:00:00Z',
  membership_role: 'owner',
  member_count: 1,
  can_upload: true,
  can_download: true,
  can_search_context: true,
  can_manage_members: true,
  can_delete: true,
}

const DOCUMENT: DocumentUpload = {
  id: 'doc-sheet-1',
  workspace_id: 'ws-1',
  original_filename: 'summary.xlsx',
  detected_media_type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  size_bytes: 2048,
  sha256: 'abc123',
  status: 'ready',
  created_by_user_id: 'u-1',
  created_at: '2026-01-01T00:00:00Z',
  duplicate: false,
  row_count: 2,
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  clearDocumentCache()
  clearSheetMarkupCache()
})

describe('DocumentSheetPreview', () => {
  it('switches between workbook tabs without hanging and reuses cached markup', async () => {
    const fetchSpy = vi
      .spyOn(api, 'fetchDocumentBlob')
      .mockResolvedValue(makeMultiSheetWorkbook())

    render(
      <DocumentSheetPreview
        document={DOCUMENT}
        workspace={WORKSPACE}
        onUnauthorized={vi.fn()}
      />,
    )

    const preview = await screen.findByTestId('sheet-preview')
    expect(preview.textContent).toContain('Revenue-Alpha')
    expect(cachedSheetMarkup('doc-sheet-1:xlsx')).not.toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Costs' }))

    await waitFor(() => {
      expect(screen.getByTestId('sheet-preview').textContent).toContain('Costs-Beta')
    })
    expect(screen.queryByText('Parsing spreadsheet…')).toBeNull()
    expect(fetchSpy).toHaveBeenCalledTimes(1)
    expect(cachedSheetMarkup('doc-sheet-1:xlsx', 'Costs')).not.toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Revenue' }))
    await waitFor(() => {
      expect(screen.getByTestId('sheet-preview').textContent).toContain('Revenue-Alpha')
    })
    expect(fetchSpy).toHaveBeenCalledTimes(1)
  })
})
