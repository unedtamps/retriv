import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from './api'
import { DocumentVersionsDialog } from './components/DocumentVersionsDialog'
import type {
  DocumentProfile,
  DocumentUpload,
  DocumentVersionGroup,
  DocumentVersionMember,
  DocumentVersionsDetail,
  Workspace,
} from './types'

const workspace: Workspace = {
  id: 'ws-1',
  slug: 'finance',
  name: 'Finance',
  description: 'Financial reports and policies.',
  created_at: '2026-01-01T00:00:00Z',
  membership_role: 'owner',
  member_count: 2,
  can_upload: true,
  can_download: true,
  can_search_context: true,
  can_manage_members: true,
  can_delete: true,
}

const profile: DocumentProfile = {
  status: 'enriched',
  title: 'Kebijakan Cuti Karyawan 2026',
  doc_category: 'policy_sop',
  doc_subtype: 'HR Leave Policy',
  language: 'id',
  primary_entities: [{ name: 'PT Nusantara', type: 'company', aliases: [] }],
  counterparties: [],
  period_label: 'FY2026',
  effective_date: '2026-01-01',
  document_number: 'SOP-HR-01',
  version_label: 'v2',
  summary: 'Pembaruan aturan cuti tahunan 2026.',
  topics: ['leave', 'hr'],
  model: 'gpt-4o-mini',
  updated_at: '2026-01-10T00:05:00Z',
}

const document: DocumentUpload = {
  id: 'doc-2',
  workspace_id: workspace.id,
  original_filename: 'SOP_Cuti_2026.pdf',
  detected_media_type: 'application/pdf',
  size_bytes: 24576,
  sha256: 'b'.repeat(64),
  status: 'ready',
  created_by_user_id: 'user-1',
  created_at: '2026-01-10T00:00:00Z',
  duplicate: false,
  row_count: 0,
  profile,
  version: null,
  pending_version_suggestions: 0,
}

/** Members arrive oldest-to-newest, version_rank 1..N. */
const members: DocumentVersionMember[] = [
  {
    document_id: 'doc-1',
    filename: 'SOP_Cuti_2024.pdf',
    title: 'Kebijakan Cuti Karyawan 2024',
    period_label: 'FY2024',
    effective_date: '2024-01-01',
    version_label: 'v1',
    version_rank: 1,
    is_latest: false,
    version_note: null,
    linked_at: '2026-01-10T00:05:00Z',
    created_at: '2025-01-10T00:00:00Z',
  },
  {
    document_id: 'doc-2',
    filename: 'SOP_Cuti_2026.pdf',
    title: 'Kebijakan Cuti Karyawan 2026',
    period_label: 'FY2026',
    effective_date: '2026-01-01',
    version_label: 'v2',
    version_rank: 2,
    is_latest: true,
    version_note: 'Updated leave quota',
    linked_at: '2026-01-10T00:05:00Z',
    created_at: '2026-01-10T00:00:00Z',
  },
  {
    document_id: 'doc-3',
    filename: 'SOP_Cuti_2027.pdf',
    title: 'Kebijakan Cuti Karyawan 2027',
    period_label: 'FY2027',
    effective_date: '2027-01-01',
    version_label: 'v3',
    version_rank: 3,
    is_latest: false,
    version_note: null,
    linked_at: '2026-06-01T00:05:00Z',
    created_at: '2026-06-01T00:00:00Z',
  },
]

const group: DocumentVersionGroup = {
  group_id: 'grp-1',
  name: 'PT Nusantara — HR Leave Policy',
  relation_kind: 'periodic_series',
  members,
}

function detailWith(
  detailGroup: DocumentVersionGroup | null,
  detailProfile: DocumentProfile | null = profile,
): DocumentVersionsDetail {
  return {
    document_id: document.id,
    workspace_id: workspace.id,
    profile: detailProfile,
    group: detailGroup,
    pending_suggestions: [],
  }
}

function reorderGroup(memberOrder: string[]): DocumentVersionGroup {
  return {
    ...group,
    members: memberOrder.map((documentId, index) => ({
      ...members.find((member) => member.document_id === documentId)!,
      version_rank: index + 1,
      is_latest: index === memberOrder.length - 1,
    })),
  }
}

function renderDialog(options: { canManage?: boolean } = {}) {
  const onChanged = vi.fn()
  const onNotice = vi.fn()
  render(
    <DocumentVersionsDialog
      workspace={workspace}
      document={document}
      workspaceDocuments={[]}
      canManage={options.canManage ?? true}
      canView
      onChanged={onChanged}
      onUnauthorized={vi.fn()}
      onNotice={onNotice}
      onClose={vi.fn()}
    />,
  )
  return { onChanged, onNotice }
}

describe('DocumentVersionsDialog ordering and dates', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
  })

  it('moves members up and down by sending the oldest-to-newest member order', async () => {
    const user = userEvent.setup()
    vi.spyOn(api, 'getDocumentVersions').mockResolvedValue(detailWith(group))
    const updateSpy = vi
      .spyOn(api, 'updateVersionGroup')
      .mockImplementation(async (_workspaceId, _groupId, input) =>
        input.member_order === undefined ? group : reorderGroup(input.member_order),
      )
    const { onChanged } = renderDialog()

    const dialog = await screen.findByRole('dialog')
    const rows = within(dialog).getAllByRole('listitem')
    expect(rows).toHaveLength(3)
    // Newest-first display: v3, v2, v1.
    expect(within(rows[0]!).getByText('SOP_Cuti_2027.pdf')).toBeInTheDocument()

    expect(
      within(dialog).getByRole('button', { name: 'Move SOP_Cuti_2027.pdf up' }),
    ).toBeDisabled()
    expect(
      within(dialog).getByRole('button', { name: 'Move SOP_Cuti_2024.pdf down' }),
    ).toBeDisabled()

    // Move the oldest revision one step newer.
    await user.click(within(dialog).getByRole('button', { name: 'Move SOP_Cuti_2024.pdf up' }))
    await waitFor(() => {
      expect(updateSpy).toHaveBeenLastCalledWith('ws-1', 'grp-1', {
        member_order: ['doc-2', 'doc-1', 'doc-3'],
      })
    })
    expect(onChanged).toHaveBeenCalled()

    // Display order is now v3, v1, v2 — move the newest revision one step older.
    await user.click(within(dialog).getByRole('button', { name: 'Move SOP_Cuti_2027.pdf down' }))
    await waitFor(() => {
      expect(updateSpy).toHaveBeenLastCalledWith('ws-1', 'grp-1', {
        member_order: ['doc-2', 'doc-3', 'doc-1'],
      })
    })
    expect(updateSpy).toHaveBeenCalledTimes(2)
  })

  it('sorts the group chronologically', async () => {
    const user = userEvent.setup()
    vi.spyOn(api, 'getDocumentVersions').mockResolvedValue(detailWith(group))
    const updateSpy = vi.spyOn(api, 'updateVersionGroup').mockResolvedValue(group)
    const { onChanged, onNotice } = renderDialog()

    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: 'Sort by date' }))

    await waitFor(() => {
      expect(updateSpy).toHaveBeenCalledWith('ws-1', 'grp-1', { sort_by: 'chronological' })
    })
    expect(onChanged).toHaveBeenCalled()
    expect(onNotice).toHaveBeenCalledWith('Version order sorted by date.')
  })

  it('edits the period label and effective date inline', async () => {
    const user = userEvent.setup()
    vi.spyOn(api, 'getDocumentVersions').mockResolvedValue(detailWith(group))
    const nextProfile: DocumentProfile = {
      ...profile,
      period_label: 'Q1 FY2027',
      effective_date: '2027-04-01',
    }
    const updateSpy = vi
      .spyOn(api, 'updateDocumentProfile')
      .mockResolvedValue(detailWith(group, nextProfile))
    const { onChanged, onNotice } = renderDialog()

    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: 'Edit date' }))

    const periodInput = within(dialog).getByLabelText('Period')
    const dateInput = within(dialog).getByLabelText('Effective date')
    expect(periodInput).toHaveValue('FY2026')
    expect(dateInput).toHaveValue('2026-01-01')

    await user.clear(periodInput)
    await user.type(periodInput, 'Q1 FY2027')
    fireEvent.change(dateInput, { target: { value: '2027-04-01' } })
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))

    await waitFor(() => {
      expect(updateSpy).toHaveBeenCalledWith('ws-1', 'doc-2', {
        period_label: 'Q1 FY2027',
        effective_date: '2027-04-01',
      })
    })
    expect(onChanged).toHaveBeenCalled()
    expect(onNotice).toHaveBeenCalledWith('Document date updated.')
    expect(await within(dialog).findByText('Q1 FY2027 · 2027-04-01')).toBeInTheDocument()
    expect(within(dialog).queryByLabelText('Period')).not.toBeInTheDocument()
  })

  it('hides ordering and editing controls without manage access', async () => {
    vi.spyOn(api, 'getDocumentVersions').mockResolvedValue(detailWith(group))
    renderDialog({ canManage: false })

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).queryByRole('button', { name: 'Sort by date' })).not.toBeInTheDocument()
    expect(
      within(dialog).queryByRole('button', { name: 'Move SOP_Cuti_2026.pdf up' }),
    ).not.toBeInTheDocument()
    expect(within(dialog).queryByRole('button', { name: 'Move SOP_Cuti_2026.pdf down' })).not.toBeInTheDocument()
    expect(within(dialog).queryByRole('button', { name: 'Edit date' })).not.toBeInTheDocument()
    expect(within(dialog).getByText('FY2026 · 2026-01-01')).toBeInTheDocument()
  })
})
