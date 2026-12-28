import { useState } from 'react'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../api'
import type { ApiResource } from '../hooks/useApiResource'
import type { WorkspaceDocumentsData } from '../hooks/useWorkspaceDocuments'
import type {
  DocumentGraph,
  DocumentSearchHit,
  DocumentUpload,
  DocumentVersionsDetail,
  DocumentVersionSuggestion,
  Workspace,
} from '../types'
import { DocumentSearch } from './DocumentSearch'
import { DocumentTable } from './DocumentTable'
import { DocumentVersionsDialog } from './DocumentVersionsDialog'
import { DocumentViewerDrawer } from './DocumentViewerDrawer'
import { WorkspaceDocumentsPage } from './WorkspaceDocumentsPage'

vi.mock('../lib/pdf', () => ({
  loadPdf: vi.fn(async () => ({
    pdf: { numPages: 1 },
    destroy: vi.fn(async () => undefined),
  })),
  renderPdfPage: vi.fn(() => ({
    promise: Promise.resolve({ width: 600, height: 800 }),
    cancel: vi.fn(),
  })),
  renderPdfTextLayer: vi.fn(() => ({
    promise: Promise.resolve(),
    cancel: vi.fn(),
  })),
}))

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

const docV1: DocumentUpload = {
  id: 'doc-v1-1111',
  workspace_id: 'ws-1',
  original_filename: 'SOP_Cuti_2024.pdf',
  detected_media_type: 'application/pdf',
  size_bytes: 20480,
  sha256: 'a'.repeat(64),
  status: 'ready',
  created_by_user_id: 'user-1',
  created_at: '2025-01-10T00:00:00Z',
  duplicate: false,
  row_count: 0,
  profile: {
    status: 'enriched',
    title: 'Kebijakan Cuti Karyawan 2024',
    doc_category: 'policy_sop',
    doc_subtype: 'HR Leave Policy',
    primary_entities: [{ name: 'PT Nusantara', type: 'company', aliases: [] }],
    counterparties: [],
    effective_date: '2024-01-01',
    period_label: 'FY2024',
    document_number: 'SOP-HR-01',
    version_label: 'v1',
    language: 'id',
    summary: 'Aturan cuti tahunan 2024.',
    topics: ['leave', 'hr'],
    model: 'gpt-4o-mini',
    updated_at: '2025-01-10T00:05:00Z',
  },
  version: {
    group_id: 'grp-1',
    group_name: 'PT Nusantara — HR Leave Policy',
    relation_kind: 'supersedes',
    version_rank: 1,
    version_count: 2,
    is_latest: false,
    is_superseded: true,
    latest_document_id: 'doc-v2-2222',
    latest_filename: 'SOP_Cuti_2026.pdf',
    latest_period_label: 'FY2026',
    version_note: null,
  },
  pending_version_suggestions: 0,
}

const docV2: DocumentUpload = {
  id: 'doc-v2-2222',
  workspace_id: 'ws-1',
  original_filename: 'SOP_Cuti_2026.pdf',
  detected_media_type: 'application/pdf',
  size_bytes: 24576,
  sha256: 'b'.repeat(64),
  status: 'ready',
  created_by_user_id: 'user-1',
  created_at: '2026-01-10T00:00:00Z',
  duplicate: false,
  row_count: 0,
  profile: {
    status: 'enriched',
    title: 'Kebijakan Cuti Karyawan 2026',
    doc_category: 'policy_sop',
    doc_subtype: 'HR Leave Policy',
    primary_entities: [{ name: 'PT Nusantara', type: 'company', aliases: [] }],
    counterparties: [],
    effective_date: '2026-01-01',
    period_label: 'FY2026',
    document_number: 'SOP-HR-01',
    version_label: 'v2',
    language: 'id',
    summary: 'Pembaruan aturan cuti tahunan 2026.',
    topics: ['leave', 'hr'],
    model: 'gpt-4o-mini',
    updated_at: '2026-01-10T00:05:00Z',
  },
  version: {
    group_id: 'grp-1',
    group_name: 'PT Nusantara — HR Leave Policy',
    relation_kind: 'supersedes',
    version_rank: 2,
    version_count: 2,
    is_latest: true,
    is_superseded: false,
    latest_document_id: 'doc-v2-2222',
    latest_filename: 'SOP_Cuti_2026.pdf',
    latest_period_label: 'FY2026',
    version_note: 'Updated leave quota',
  },
  pending_version_suggestions: 1,
}

const docCandidate: DocumentUpload = {
  id: 'doc-v3-3333',
  workspace_id: 'ws-1',
  original_filename: 'SOP_Cuti_2026_Rev2.pdf',
  detected_media_type: 'application/pdf',
  size_bytes: 25600,
  sha256: 'c'.repeat(64),
  status: 'ready',
  created_by_user_id: 'user-1',
  created_at: '2026-06-15T00:00:00Z',
  duplicate: false,
  row_count: 0,
  profile: {
    status: 'basic',
    title: 'SOP Cuti 2026 Rev 2',
    doc_category: 'policy_sop',
    doc_subtype: 'HR Leave Policy',
    primary_entities: [{ name: 'PT Nusantara', type: 'company', aliases: [] }],
    counterparties: [],
    effective_date: '2026-06-01',
    period_label: 'H2 2026',
    document_number: 'SOP-HR-01',
    version_label: 'Rev2',
    language: 'id',
    summary: null,
    topics: [],
    model: null,
    updated_at: '2026-06-15T00:01:00Z',
  },
  version: null,
  pending_version_suggestions: 1,
}

function quarterlyFiling(rank: number, isLatest: boolean): DocumentUpload {
  return {
    id: `doc-q${rank}-q${rank}q${rank}`,
    workspace_id: 'ws-1',
    original_filename: `Q${rank}_Filing_2026.pdf`,
    detected_media_type: 'application/pdf',
    size_bytes: 30000 + rank * 1024,
    sha256: String(rank).repeat(64),
    status: 'ready',
    created_by_user_id: 'user-1',
    created_at: `2026-0${rank}-15T00:00:00Z`,
    duplicate: false,
    row_count: 0,
    profile: {
      status: 'enriched',
      title: `Quarterly filing Q${rank} 2026`,
      doc_category: 'financial_report',
      doc_subtype: 'Quarterly report',
      primary_entities: [{ name: 'PT Nusantara', type: 'company', aliases: [] }],
      counterparties: [],
      effective_date: `2026-0${rank}-01`,
      period_label: `Q${rank} 2026`,
      document_number: 'FR-2026-Q',
      version_label: `Q${rank}`,
      language: 'id',
      summary: null,
      topics: [],
      model: 'gpt-4o-mini',
      updated_at: `2026-0${rank}-15T00:05:00Z`,
    },
    version: {
      group_id: 'grp-q',
      group_name: 'PT Nusantara — Quarterly filings 2026',
      relation_kind: 'periodic_series',
      version_rank: rank,
      version_count: 3,
      is_latest: isLatest,
      is_superseded: false,
      latest_document_id: 'doc-q3-q3q3',
      latest_filename: 'Q3_Filing_2026.pdf',
      latest_period_label: 'Q3 2026',
      version_note: null,
    },
    pending_version_suggestions: 0,
  }
}

const q1Filing = quarterlyFiling(1, false)
const q2Filing = quarterlyFiling(2, false)
const q3Filing = quarterlyFiling(3, true)

const annualReview: DocumentUpload = {
  id: 'doc-annual-9999',
  workspace_id: 'ws-1',
  original_filename: 'Annual_Review_2026.pdf',
  detected_media_type: 'application/pdf',
  size_bytes: 51200,
  sha256: 'd'.repeat(64),
  status: 'ready',
  created_by_user_id: 'user-1',
  created_at: '2026-12-01T00:00:00Z',
  duplicate: false,
  row_count: 0,
  profile: null,
  version: null,
  pending_version_suggestions: 0,
}

const pendingSuggestion: DocumentVersionSuggestion = {
  id: 'sug-1',
  workspace_id: 'ws-1',
  status: 'pending',
  confidence: 0.91,
  suggested_relation: 'supersedes',
  suggested_newer_document_id: 'doc-v3-3333',
  reasons: ['Same document number (SOP-HR-01)', 'Same primary entity (PT Nusantara)'],
  document_a: {
    document_id: 'doc-v2-2222',
    filename: 'SOP_Cuti_2026.pdf',
    title: 'Kebijakan Cuti Karyawan 2026',
    doc_category: 'policy_sop',
    doc_subtype: 'HR Leave Policy',
    period_label: 'FY2026',
    effective_date: '2026-01-01',
    version_label: 'v2',
    primary_entities: ['PT Nusantara'],
    created_at: '2026-01-10T00:00:00Z',
  },
  document_b: {
    document_id: 'doc-v3-3333',
    filename: 'SOP_Cuti_2026_Rev2.pdf',
    title: 'SOP Cuti 2026 Rev 2',
    doc_category: 'policy_sop',
    doc_subtype: 'HR Leave Policy',
    period_label: 'H2 2026',
    effective_date: '2026-06-01',
    version_label: 'Rev2',
    primary_entities: ['PT Nusantara'],
    created_at: '2026-06-15T00:00:00Z',
  },
  created_at: '2026-06-15T00:02:00Z',
  resolved_at: null,
}

function makeResource(items: DocumentUpload[]): ApiResource<WorkspaceDocumentsData> {
  return {
    data: { items, total: items.length, offset: 0, limit: 50, complete: true },
    loading: false,
    error: null,
    reload: vi.fn(),
    setData: vi.fn(),
  }
}

function makeGraph(items: DocumentUpload[]): DocumentGraph {
  return {
    workspace_id: workspace.id,
    nodes: items.map((item) => ({
      document_id: item.id,
      filename: item.original_filename,
      title: item.profile?.title ?? null,
      doc_category: item.profile?.doc_category ?? '',
      doc_subtype: item.profile?.doc_subtype ?? null,
      period_label: item.profile?.period_label ?? null,
      effective_date: item.profile?.effective_date ?? null,
      status: item.status,
      primary_entity: item.profile?.primary_entities?.[0]?.name ?? null,
      version_group_id: item.version?.group_id ?? null,
      version_group_name: item.version?.group_name ?? null,
      version_relation_kind: item.version?.relation_kind ?? null,
      version_rank: item.version?.version_rank ?? null,
      version_count: item.version?.version_count ?? null,
      is_latest: item.version?.is_latest ?? null,
      is_superseded: item.version?.is_superseded ?? false,
    })),
    edges: [],
  }
}

describe('document intelligence and versioning UI', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
  })

  it('shows metadata subtitles, version badges, and collapses superseded versions in the table', async () => {
    const user = userEvent.setup()

    render(
      <DocumentTable
        documents={[docV1, docV2, docCandidate]}
        total={3}
        loading={false}
        error={null}
        canDelete
        canView
        onView={vi.fn()}
        onInspectVersions={vi.fn()}
        onDelete={vi.fn()}
      />,
    )

    const table = screen.getByRole('table')

    // Latest version sits on top; the superseded 2024 file stays collapsed.
    expect(within(table).getByText('SOP_Cuti_2026.pdf')).toBeInTheDocument()
    expect(within(table).getByRole('button', { name: 'Latest · v2/2' })).toBeInTheDocument()
    expect(within(table).queryByText('SOP_Cuti_2024.pdf')).not.toBeInTheDocument()
    expect(
      within(table).queryByText('PT Nusantara · HR Leave Policy · FY2024'),
    ).not.toBeInTheDocument()

    // Expanding the dropdown reveals the older version with its own metadata.
    await user.click(within(table).getByRole('button', { name: '1 superseded' }))
    expect(within(table).getByText('SOP_Cuti_2024.pdf')).toBeInTheDocument()
    expect(within(table).getByText('PT Nusantara · HR Leave Policy · FY2024')).toBeInTheDocument()
    expect(within(table).getByRole('button', { name: 'Superseded · v1/2' })).toBeInTheDocument()

    // Collapsing it tucks the older version away again.
    await user.click(within(table).getByRole('button', { name: '1 superseded' }))
    expect(within(table).queryByText('SOP_Cuti_2024.pdf')).not.toBeInTheDocument()
  })

  it('shows the pending version suggestions banner and confirms a suggestion', async () => {
    const user = userEvent.setup()
    const documents = makeResource([docV1, docV2, docCandidate])
    const onNotice = vi.fn()

    vi.spyOn(api, 'listVersionSuggestions')
      .mockResolvedValueOnce({
        items: [pendingSuggestion],
        total: 1,
      })
      .mockResolvedValue({
        items: [],
        total: 0,
      })
    vi.spyOn(api, 'getDocumentGraph').mockResolvedValue(
      makeGraph([docV1, docV2, docCandidate]),
    )
    const confirmSpy = vi.spyOn(api, 'confirmVersionSuggestion').mockResolvedValue({
      group_id: 'grp-1',
      name: 'PT Nusantara — HR Leave Policy',
      relation_kind: 'supersedes',
      members: [],
    })

    render(
      <WorkspaceDocumentsPage
        workspace={workspace}
        documents={documents}
        canView
        onView={vi.fn()}
        onUpload={vi.fn()}
        onDeleteDocument={vi.fn()}
        onNotice={onNotice}
      />,
    )

    const banner = await screen.findByRole('region', { name: 'Pending version suggestions' })
    expect(within(banner).getByText('1 potential version match detected')).toBeInTheDocument()
    await user.click(within(banner).getByRole('button', { name: 'Review' }))
    expect(within(banner).getByText(/Same document number \(SOP-HR-01\)/)).toBeInTheDocument()

    await user.click(within(banner).getByRole('button', { name: 'Confirm' }))
    await waitFor(() => {
      expect(confirmSpy).toHaveBeenCalledWith('ws-1', 'sug-1', {
        newer_document_id: 'doc-v3-3333',
        relation_kind: 'supersedes',
      })
    })
    expect(onNotice).toHaveBeenCalledWith('Version link confirmed.')
  })

  it('groups periodic series with the latest period on top and older periods nested newest-first', async () => {
    const user = userEvent.setup()

    render(
      <DocumentTable
        documents={[q1Filing, q2Filing, q3Filing, annualReview]}
        total={4}
        loading={false}
        error={null}
        canDelete
        onInspectVersions={vi.fn()}
        onDelete={vi.fn()}
      />,
    )

    const table = screen.getByRole('table')
    expect(within(table).getByText('Q3_Filing_2026.pdf')).toBeInTheDocument()
    expect(within(table).getByRole('button', { name: 'Series · latest (3)' })).toBeInTheDocument()
    expect(within(table).queryByText('Q2_Filing_2026.pdf')).not.toBeInTheDocument()
    expect(within(table).queryByText('Q1_Filing_2026.pdf')).not.toBeInTheDocument()

    await user.click(within(table).getByRole('button', { name: '2 earlier periods' }))

    const expandedNames = within(table)
      .getAllByText(/^(Q[123]_Filing_2026|Annual_Review_2026)\.pdf$/)
      .map((node) => node.textContent)
    expect(expandedNames).toEqual([
      'Q3_Filing_2026.pdf',
      'Q2_Filing_2026.pdf',
      'Q1_Filing_2026.pdf',
      'Annual_Review_2026.pdf',
    ])
    expect(within(table).getByText('Series · #2/3')).toBeInTheDocument()
    expect(within(table).getByText('Series · #1/3')).toBeInTheDocument()

    // Sorting re-orders groups without breaking the nested older periods.
    await user.click(within(table).getByRole('button', { name: 'Name' }))
    const sortedNames = within(table)
      .getAllByText(/^(Q[123]_Filing_2026|Annual_Review_2026)\.pdf$/)
      .map((node) => node.textContent)
    expect(sortedNames).toEqual([
      'Annual_Review_2026.pdf',
      'Q3_Filing_2026.pdf',
      'Q2_Filing_2026.pdf',
      'Q1_Filing_2026.pdf',
    ])
  })

  it('auto-expands a collapsed group when focusDocumentId targets an older version and still allows collapsing it', async () => {
    const user = userEvent.setup()

    render(
      <DocumentTable
        documents={[docV1, docV2]}
        total={2}
        loading={false}
        error={null}
        canDelete
        onDelete={vi.fn()}
        focusDocumentId={docV1.id}
      />,
    )

    const table = screen.getByRole('table')
    expect(within(table).getByText('SOP_Cuti_2024.pdf')).toBeInTheDocument()
    expect(table.querySelector(`[data-document-id="${docV1.id}"]`)).not.toBeNull()
    const collapseBtn = within(table).getByRole('button', {
      name: 'Hide 1 older version of SOP_Cuti_2026.pdf',
    })
    expect(collapseBtn).toHaveAttribute('aria-expanded', 'true')

    await user.click(collapseBtn)
    expect(within(table).queryByText('SOP_Cuti_2024.pdf')).not.toBeInTheDocument()
  })

  it('opens DocumentVersionsDialog and supports inspecting history and switching relation mode', async () => {
    const user = userEvent.setup()
    const onNotice = vi.fn()

    const detail: DocumentVersionsDetail = {
      document_id: docV2.id,
      workspace_id: workspace.id,
      profile: docV2.profile ?? null,
      group: {
        group_id: 'grp-1',
        name: 'PT Nusantara — HR Leave Policy',
        relation_kind: 'supersedes',
        members: [
          {
            document_id: docV1.id,
            filename: docV1.original_filename,
            title: 'Kebijakan Cuti Karyawan 2024',
            version_label: 'v1',
            version_rank: 1,
            is_latest: false,
            version_note: null,
            period_label: 'FY2024',
            effective_date: '2024-01-01',
            linked_at: '2026-01-10T00:05:00Z',
            created_at: docV1.created_at,
          },
          {
            document_id: docV2.id,
            filename: docV2.original_filename,
            title: 'Kebijakan Cuti Karyawan 2026',
            version_label: 'v2',
            version_rank: 2,
            is_latest: true,
            version_note: 'Updated leave quota',
            period_label: 'FY2026',
            effective_date: '2026-01-01',
            linked_at: '2026-01-10T00:05:00Z',
            created_at: docV2.created_at,
          },
        ],
      },
      pending_suggestions: [],
    }
    vi.spyOn(api, 'getDocumentVersions').mockResolvedValue(detail)
    const updateSpy = vi.spyOn(api, 'updateVersionGroup').mockResolvedValue({
      ...detail.group!,
      relation_kind: 'periodic_series',
    })

    render(
      <DocumentVersionsDialog
        workspace={workspace}
        document={docV2}
        workspaceDocuments={[docV1, docV2, docCandidate]}
        canManage
        canView
        onOpenDocument={vi.fn()}
        onChanged={vi.fn()}
        onUnauthorized={vi.fn()}
        onNotice={onNotice}
        onClose={vi.fn()}
      />,
    )

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('Kebijakan Cuti Karyawan 2026')).toBeInTheDocument()
    expect(within(dialog).getByText('PT Nusantara — HR Leave Policy')).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: 'Periodic series' }))
    await waitFor(() => {
      expect(updateSpy).toHaveBeenCalledWith('ws-1', 'grp-1', {
        relation_kind: 'periodic_series',
      })
    })
  })

  it('shows a superseded banner in DocumentViewerDrawer with an Open latest action', async () => {
    const user = userEvent.setup()
    const onOpenDocument = vi.fn()
    vi.spyOn(api, 'fetchDocumentBlob').mockResolvedValue(
      new Blob(['%PDF-1.7 fake'], { type: 'application/pdf' }),
    )

    render(
      <DocumentViewerDrawer
        document={docV1}
        workspace={workspace}
        onUnauthorized={vi.fn()}
        onClose={vi.fn()}
        onOpenDocument={onOpenDocument}
      />,
    )

    const note = screen.getByRole('note')
    expect(within(note).getByText(/Superseded revision/)).toBeInTheDocument()
    expect(within(note).getByText('SOP_Cuti_2026.pdf')).toBeInTheDocument()

    await user.click(within(note).getByRole('button', { name: 'Open latest' }))
    expect(onOpenDocument).toHaveBeenCalledWith('doc-v2-2222')
  })

  it('displays metadata subtitle and version badge on DocumentSearch hits', async () => {
    const user = userEvent.setup()
    const hit: DocumentSearchHit = {
      document_id: docV1.id,
      workspace_id: workspace.id,
      workspace_name: workspace.name,
      filename: docV1.original_filename,
      media_type: 'application/pdf',
      size_bytes: 20480,
      status: 'ready',
      row_count: 0,
      created_at: docV1.created_at,
      title: 'Kebijakan Cuti Karyawan 2024',
      doc_category: 'policy_sop',
      doc_subtype: 'HR Leave Policy',
      primary_entities: ['PT Nusantara'],
      period_label: 'FY2024',
      version: docV1.version,
    }
    vi.spyOn(api, 'searchDocuments').mockResolvedValue({ items: [hit], total: 1 })

    function ControlledSearch() {
      const [query, setQuery] = useState('')
      return (
        <DocumentSearch
          value={query}
          onChange={setQuery}
          onOpenDocument={vi.fn()}
          onUnauthorized={vi.fn()}
        />
      )
    }

    render(<ControlledSearch />)

    const input = screen.getByLabelText('Search documents')
    await user.type(input, 'Nusantara')

    expect(await screen.findByText('PT Nusantara · HR Leave Policy · FY2024')).toBeInTheDocument()
    expect(screen.getByText('Superseded · v1/2')).toBeInTheDocument()
  })
})
