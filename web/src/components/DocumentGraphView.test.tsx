import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../api'
import type { ApiResource } from '../hooks/useApiResource'
import type { WorkspaceDocumentsData } from '../hooks/useWorkspaceDocuments'
import type {
  DocumentGraph,
  DocumentGraphEdge,
  DocumentGraphNode,
  DocumentUpload,
  DocumentVersionGroup,
  DocumentVersionsDetail,
  Workspace,
} from '../types'
import { WorkspaceDocumentsPage } from './WorkspaceDocumentsPage'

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

function makeUpload(id: string, filename: string, patch: Partial<DocumentUpload> = {}): DocumentUpload {
  return {
    id,
    workspace_id: workspace.id,
    original_filename: filename,
    detected_media_type: 'application/pdf',
    size_bytes: 20480,
    sha256: id.padEnd(64, 'a').slice(0, 64),
    status: 'ready',
    created_by_user_id: 'user-1',
    created_at: '2026-01-10T00:00:00Z',
    duplicate: false,
    row_count: 0,
    profile: null,
    version: null,
    pending_version_suggestions: 0,
    ...patch,
  }
}

const uploads = [
  makeUpload('doc-a', 'Merger_Agreement_2024.pdf'),
  makeUpload('doc-b', 'Merger_Agreement_2026.pdf'),
  makeUpload('doc-c', 'Board_Resolution.pdf'),
]

function makeNode(
  id: string,
  filename: string,
  patch: Partial<DocumentGraphNode> = {},
): DocumentGraphNode {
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
  patch: Partial<DocumentGraphEdge> & Pick<DocumentGraphEdge, 'id'>,
): DocumentGraphEdge {
  return {
    kind: 'relation',
    source_document_id: 'doc-a',
    target_document_id: 'doc-c',
    relation_type: 'AMENDS',
    confidence: 1,
    label: null,
    group_id: null,
    relation_id: null,
    suggestion_id: null,
    suggested_relation: null,
    reasons: [],
    ...patch,
  }
}

const graph: DocumentGraph = {
  workspace_id: workspace.id,
  nodes: [
    makeNode('doc-a', 'Merger_Agreement_2024.pdf', {
      title: 'Merger Agreement 2024',
      version_group_id: 'grp-1',
      version_group_name: 'Merger agreement',
      version_relation_kind: 'supersedes',
      version_rank: 1,
      version_count: 2,
      is_latest: false,
      is_superseded: true,
    }),
    makeNode('doc-b', 'Merger_Agreement_2026.pdf', {
      title: 'Merger Agreement 2026',
      version_group_id: 'grp-1',
      version_group_name: 'Merger agreement',
      version_relation_kind: 'supersedes',
      version_rank: 2,
      version_count: 2,
      is_latest: true,
    }),
    makeNode('doc-c', 'Board_Resolution.pdf', { doc_category: 'board_resolution' }),
  ],
  edges: [
    makeEdge({
      id: 'ver:grp-1:doc-b:doc-a',
      kind: 'version_supersedes',
      source_document_id: 'doc-b',
      target_document_id: 'doc-a',
      relation_type: 'supersedes',
      confidence: null,
      group_id: 'grp-1',
    }),
    makeEdge({
      id: 'rel:rel-1',
      kind: 'relation',
      source_document_id: 'doc-a',
      target_document_id: 'doc-c',
      relation_type: 'AMENDS',
      relation_id: 'rel-1',
      label: 'Amends the board resolution',
    }),
    makeEdge({
      id: 'sug:sug-1',
      kind: 'suggestion',
      source_document_id: 'doc-b',
      target_document_id: 'doc-c',
      relation_type: 'supersedes',
      confidence: 0.92,
      suggestion_id: 'sug-1',
      suggested_relation: 'supersedes',
      reasons: ['Same document number', 'Same primary entity'],
    }),
  ],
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

interface PageOptions {
  uploads?: DocumentUpload[]
  canView?: boolean
  canReindex?: boolean
  focusDocumentId?: string | null
  onReindex?: (document: DocumentUpload) => void
  onDeleteDocument?: (document: DocumentUpload) => void
}

function pageElement(target: Workspace = workspace, options: PageOptions = {}) {
  const items = options.uploads ?? uploads
  return (
    <WorkspaceDocumentsPage
      workspace={target}
      documents={makeResource(items)}
      focusDocumentId={options.focusDocumentId ?? null}
      canView={options.canView ?? true}
      onView={vi.fn()}
      onUpload={vi.fn()}
      onDeleteDocument={options.onDeleteDocument ?? vi.fn()}
      canReindex={options.canReindex ?? true}
      onReindex={options.onReindex ?? vi.fn()}
      onNotice={vi.fn()}
    />
  )
}

function renderPage(target: Workspace = workspace, options: PageOptions = {}) {
  return render(pageElement(target, options))
}

async function findCanvasAndWaitForGraph() {
  const canvas = await screen.findByRole('region', { name: 'Document canvas' })
  await screen.findByText(/3 docs . 3 arrows/)
  return canvas
}

describe('document graph canvas view', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    window.localStorage.clear()
    vi.spyOn(api, 'listVersionSuggestions').mockResolvedValue({ items: [], total: 0 })
    vi.spyOn(api, 'getDocumentGraph').mockResolvedValue(graph)
  })

  it('renders the interactive document canvas immediately without list or canvas tabs', async () => {
    const getGraph = vi.mocked(api.getDocumentGraph)
    renderPage()

    const canvas = await screen.findByRole('region', { name: 'Document canvas' })
    await waitFor(() =>
      expect(getGraph).toHaveBeenCalledWith('ws-1', expect.anything()),
    )
    expect(screen.queryByRole('tab', { name: 'List' })).not.toBeInTheDocument()
    expect(screen.queryByRole('tab', { name: 'Canvas' })).not.toBeInTheDocument()
    expect(screen.queryByRole('tablist', { name: 'Documents view' })).not.toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()

    // Excalidraw-style on-canvas toolbar shows Select, Arrow, and all 6 connection options directly.
    const toolbar = screen.getByRole('toolbar', { name: 'Canvas arrow tools' })
    expect(within(toolbar).getByRole('button', { name: 'Select' })).toBeInTheDocument()
    expect(within(toolbar).getByRole('button', { name: 'Arrow' })).toBeInTheDocument()
    expect(within(toolbar).getByRole('radio', { name: 'Supersedes' })).toBeInTheDocument()
    expect(within(toolbar).getByRole('radio', { name: 'Series' })).toBeInTheDocument()
    expect(within(toolbar).getByRole('radio', { name: 'Amends' })).toBeInTheDocument()
    expect(within(toolbar).getByRole('radio', { name: 'References' })).toBeInTheDocument()
    expect(within(toolbar).getByRole('radio', { name: 'Exhibit' })).toBeInTheDocument()
    expect(within(toolbar).getByRole('radio', { name: 'Renews' })).toBeInTheDocument()

    expect(screen.getByRole('button', { name: 'Zoom in' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Zoom out' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Fit view' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Tidy layout' })).toBeInTheDocument()
    expect(await screen.findByText(/3 docs . 3 arrows/)).toBeInTheDocument()

    // Cards are GPU-composited with translate3d transforms instead of left/top offsets.
    const cards = canvas.querySelectorAll('[data-node-id]')
    expect(cards).toHaveLength(3)
    for (const card of Array.from(cards)) {
      expect((card as HTMLElement).style.transform).toMatch(/^translate3d\(/)
    }
  })

  it('keeps the canvas rendered when the workspace changes', async () => {
    const getGraph = vi.mocked(api.getDocumentGraph)
    const view = renderPage()
    await findCanvasAndWaitForGraph()

    getGraph.mockClear()
    const secondWorkspace: Workspace = {
      ...workspace,
      id: 'ws-2',
      slug: 'legal',
      name: 'Legal',
      description: 'Litigation files.',
    }
    view.rerender(pageElement(secondWorkspace))

    await waitFor(() => expect(getGraph).toHaveBeenCalledWith('ws-2', expect.anything()))
    expect(screen.queryByRole('tab', { name: 'List' })).not.toBeInTheDocument()
    expect(screen.queryByRole('tab', { name: 'Canvas' })).not.toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
    expect(await screen.findByRole('region', { name: 'Document canvas' })).toBeInTheDocument()
  })

  it('transforms the canvas by document type and restores all cards and arrows with All', async () => {
    const user = userEvent.setup()
    renderPage()
    const canvas = await findCanvasAndWaitForGraph()

    const typeGroup = screen.getByRole('group', { name: 'Filter by document type' })
    expect(within(typeGroup).getByRole('button', { name: /^All\d*$/i })).toBeInTheDocument()
    const contractChip = within(typeGroup).getByRole('button', { name: /^contract\d*$/i })
    expect(contractChip).toBeInTheDocument()
    expect(
      within(typeGroup).getByRole('button', { name: /^board resolution\d*$/i }),
    ).toBeInTheDocument()

    await user.click(contractChip)

    // Only the matching contract cards remain in the canvas DOM (not merely dimmed).
    await waitFor(() => {
      expect(canvas.querySelector('[data-node-id="doc-c"]')).toBeNull()
    })
    expect(canvas.querySelectorAll('[data-node-id]')).toHaveLength(2)
    expect(canvas.querySelector('[data-node-id="doc-a"]')).not.toBeNull()
    expect(canvas.querySelector('[data-node-id="doc-b"]')).not.toBeNull()
    expect(within(canvas).getByText('Merger_Agreement_2024.pdf')).toBeInTheDocument()
    expect(within(canvas).getByText('Merger_Agreement_2026.pdf')).toBeInTheDocument()
    expect(within(canvas).queryByText('Board_Resolution.pdf')).not.toBeInTheDocument()

    // Cross-type arrows disappear; the internal Supersedes arrow between contracts remains.
    expect(
      within(canvas).getByRole('button', {
        name: 'Supersedes: Merger_Agreement_2026.pdf to Merger_Agreement_2024.pdf',
      }),
    ).toBeInTheDocument()
    expect(
      within(canvas).queryByRole('button', {
        name: 'Amends: Merger_Agreement_2024.pdf to Board_Resolution.pdf',
      }),
    ).not.toBeInTheDocument()
    expect(
      within(canvas).queryByRole('button', {
        name: /Suggested supersedes.*Merger_Agreement_2026\.pdf to Board_Resolution\.pdf/,
      }),
    ).not.toBeInTheDocument()
    expect(
      within(canvas).getByText(/contract · 2 docs · 1 arrow/i),
    ).toBeInTheDocument()

    await user.click(
      within(screen.getByRole('group', { name: 'Filter by document type' })).getByRole('button', {
        name: /^All\d*$/i,
      }),
    )

    await waitFor(() => {
      expect(canvas.querySelector('[data-node-id="doc-c"]')).not.toBeNull()
    })
    expect(canvas.querySelectorAll('[data-node-id]')).toHaveLength(3)
    expect(within(canvas).getByText('Board_Resolution.pdf')).toBeInTheDocument()
    expect(
      within(canvas).getByRole('button', {
        name: 'Supersedes: Merger_Agreement_2026.pdf to Merger_Agreement_2024.pdf',
      }),
    ).toBeInTheDocument()
    expect(
      within(canvas).getByRole('button', {
        name: 'Amends: Merger_Agreement_2024.pdf to Board_Resolution.pdf',
      }),
    ).toBeInTheDocument()
    expect(
      within(canvas).getByRole('button', {
        name: /Suggested supersedes.*Merger_Agreement_2026\.pdf to Board_Resolution\.pdf/,
      }),
    ).toBeInTheDocument()
    expect(await screen.findByText(/3 docs . 3 arrows/)).toBeInTheDocument()
  })

  it('shows the empty-filter state with Clear filters for a combination with zero matches', async () => {
    const user = userEvent.setup()
    renderPage()
    const canvas = await findCanvasAndWaitForGraph()

    await user.click(
      within(screen.getByRole('group', { name: 'Filter by document type' })).getByRole('button', {
        name: /^board resolution\d*$/i,
      }),
    )
    await waitFor(() => {
      expect(canvas.querySelectorAll('[data-node-id]')).toHaveLength(1)
    })

    await user.type(
      screen.getByLabelText('Filter documents by name, entity, type, or period'),
      'Merger',
    )

    expect(
      await within(canvas).findByText(/No .*documents match the current filter\./),
    ).toBeInTheDocument()
    expect(canvas.querySelectorAll('[data-node-id]')).toHaveLength(0)

    await user.click(within(canvas).getByRole('button', { name: 'Clear filters' }))

    await waitFor(() => {
      expect(canvas.querySelectorAll('[data-node-id]')).toHaveLength(3)
    })
    expect(within(canvas).getByText('Board_Resolution.pdf')).toBeInTheDocument()
    expect(await screen.findByText(/3 docs . 3 arrows/)).toBeInTheDocument()
  })

  it('finds a document from the in-canvas search box and focuses it', async () => {
    const user = userEvent.setup()
    renderPage()
    await findCanvasAndWaitForGraph()

    const input = screen.getByLabelText('Search graph documents')
    await user.type(input, 'board')

    const results = await screen.findByRole('listbox', { name: 'Graph search results' })
    const boardOption = within(results).getByRole('option', { name: /Board_Resolution\.pdf/ })
    expect(boardOption).toBeInTheDocument()
    expect(boardOption.querySelector('img')?.getAttribute('src')).toContain('data:image/svg+xml')
    expect(screen.getByTitle('1 matching document')).toBeInTheDocument()

    await user.click(boardOption)

    const details = await screen.findByLabelText('Document details')
    expect(within(details).getByText('Board_Resolution.pdf')).toBeInTheDocument()
    expect(details.querySelector('img')?.getAttribute('src')).toContain('data:image/svg+xml')
    expect(input).toHaveValue('')
  })

  it('auto-selects and focuses focusDocumentId on the canvas', async () => {
    renderPage(workspace, { focusDocumentId: 'doc-c' })

    const details = await screen.findByLabelText('Document details')
    expect(within(details).getByText('Board_Resolution.pdf')).toBeInTheDocument()
  })

  it('connects two cards via the inline on-canvas bar without opening any modal dialog', async () => {
    const user = userEvent.setup()
    const linkSpy = vi
      .spyOn(api, 'linkDocumentVersion')
      .mockResolvedValue({} as DocumentVersionsDetail)
    renderPage()
    await findCanvasAndWaitForGraph()

    await user.click(screen.getByRole('button', { name: /^Select Merger_Agreement_2024\.pdf/ }))
    const details = screen.getByLabelText('Document details')
    await user.click(within(details).getByRole('button', { name: 'Link' }))

    // Strictly on-canvas bar: zero modal dialogs!
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    const inlineBar = await screen.findByLabelText('Connect documents')
    await user.click(within(inlineBar).getByRole('radio', { name: 'Supersedes' }))
    await user.click(within(inlineBar).getByRole('button', { name: 'Connect' }))

    await waitFor(() =>
      expect(linkSpy).toHaveBeenCalledWith(
        'ws-1',
        'doc-a',
        expect.objectContaining({
          related_document_id: 'doc-b',
          direction: 'newer',
          relation_kind: 'supersedes',
        }),
      ),
    )
    await waitFor(() =>
      expect(screen.queryByLabelText('Connect documents')).not.toBeInTheDocument(),
    )
  })

  it('creates a typed AMENDS arrow directly from the inline on-canvas bar', async () => {
    const user = userEvent.setup()
    const relationSpy = vi.spyOn(api, 'createDocumentRelation').mockResolvedValue({
      id: 'rel-new',
      workspace_id: 'ws-1',
      source_document_id: 'doc-c',
      target_document_id: 'doc-a',
      relation_type: 'AMENDS',
      confidence: 1,
      evidence_note: null,
      created_at: '2026-12-26T00:00:00Z',
    })
    renderPage()
    await findCanvasAndWaitForGraph()

    // Pre-selecting Amends on the canvas toolbar sets the active arrow type.
    const toolbar = screen.getByRole('toolbar', { name: 'Canvas arrow tools' })
    await user.click(within(toolbar).getByRole('radio', { name: 'Amends' }))
    expect(within(toolbar).getByRole('button', { name: 'Arrow' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )

    await user.click(screen.getByRole('button', { name: 'Select Board_Resolution.pdf' }))
    await user.click(
      within(screen.getByLabelText('Document details')).getByRole('button', {
        name: 'Link',
      }),
    )

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    const inlineBar = await screen.findByLabelText('Connect documents')
    expect(within(inlineBar).getByRole('radio', { name: 'Amends' })).toHaveAttribute(
      'aria-checked',
      'true',
    )
    await user.click(within(inlineBar).getByRole('button', { name: 'Connect' }))

    await waitFor(() =>
      expect(relationSpy).toHaveBeenCalledWith(
        'ws-1',
        expect.objectContaining({
          source_document_id: 'doc-c',
          target_document_id: 'doc-a',
          relation_type: 'AMENDS',
        }),
      ),
    )
  })

  it('switches a version arrow between Supersedes and Periodic series directly on the canvas', async () => {
    const user = userEvent.setup()
    const updateSpy = vi.spyOn(api, 'updateVersionGroup').mockResolvedValue({
      group_id: 'grp-1',
      name: 'Merger agreement',
      relation_kind: 'periodic_series',
      members: [],
    } as DocumentVersionGroup)
    renderPage()
    await findCanvasAndWaitForGraph()

    await user.click(
      screen.getByRole('button', {
        name: 'Supersedes: Merger_Agreement_2026.pdf to Merger_Agreement_2024.pdf',
      }),
    )

    const inspector = screen.getByLabelText('Connection details')
    await user.click(within(inspector).getByRole('button', { name: 'Periodic series' }))

    await waitFor(() =>
      expect(updateSpy).toHaveBeenCalledWith('ws-1', 'grp-1', {
        relation_kind: 'periodic_series',
      }),
    )
  })

  it('deletes a relation arrow from the on-canvas connection bar', async () => {
    const user = userEvent.setup()
    const deleteSpy = vi.spyOn(api, 'deleteDocumentRelation').mockResolvedValue(undefined)
    renderPage()
    await findCanvasAndWaitForGraph()

    await user.click(
      screen.getByRole('button', {
        name: 'Amends: Merger_Agreement_2024.pdf to Board_Resolution.pdf',
      }),
    )

    const inspector = screen.getByLabelText('Connection details')
    await user.click(within(inspector).getByRole('button', { name: 'Remove connection' }))

    await waitFor(() => expect(deleteSpy).toHaveBeenCalledWith('ws-1', 'rel-1'))
  })

  it('confirms a dashed AI suggestion arrow with inline relation choice right on the canvas', async () => {
    const user = userEvent.setup()
    const confirmSpy = vi.spyOn(api, 'confirmVersionSuggestion').mockResolvedValue({
      group_id: 'grp-1',
      name: 'Merger agreement',
      relation_kind: 'periodic_series',
      members: [],
    })
    renderPage()
    await findCanvasAndWaitForGraph()

    await user.click(
      screen.getByRole('button', {
        name: /Suggested supersedes.*Merger_Agreement_2026\.pdf to Board_Resolution\.pdf/,
      }),
    )

    const inspector = screen.getByLabelText('Connection details')
    await user.click(within(inspector).getByRole('button', { name: 'Periodic series' }))
    await user.click(within(inspector).getByRole('button', { name: 'Confirm' }))

    await waitFor(() =>
      expect(confirmSpy).toHaveBeenCalledWith('ws-1', 'sug-1', {
        newer_document_id: 'doc-b',
        relation_kind: 'periodic_series',
      }),
    )
  })

  it('dismisses a dashed AI suggestion arrow right on the canvas', async () => {
    const user = userEvent.setup()
    const dismissSpy = vi.spyOn(api, 'dismissVersionSuggestion').mockResolvedValue(undefined)
    renderPage()
    await findCanvasAndWaitForGraph()

    await user.click(
      screen.getByRole('button', {
        name: /Suggested supersedes.*Merger_Agreement_2026\.pdf to Board_Resolution\.pdf/,
      }),
    )

    const inspector = screen.getByLabelText('Connection details')
    await user.click(within(inspector).getByRole('button', { name: 'Dismiss' }))

    await waitFor(() => expect(dismissSpy).toHaveBeenCalledWith('ws-1', 'sug-1'))
  })

  it('unlinks a versioned document directly from its card and updates the canvas immediately', async () => {
    const user = userEvent.setup()
    const unlinkedGraph: DocumentGraph = {
      workspace_id: workspace.id,
      nodes: graph.nodes.map((node) => ({
        ...node,
        version_group_id: null,
        version_group_name: null,
        version_relation_kind: null,
        version_rank: null,
        version_count: null,
        is_latest: null,
        is_superseded: false,
      })),
      edges: graph.edges.filter((edge) => edge.kind !== 'version_supersedes'),
    }
    const getGraphSpy = vi
      .spyOn(api, 'getDocumentGraph')
      .mockResolvedValueOnce(graph)
      .mockResolvedValue(unlinkedGraph)
    const unlinkSpy = vi.spyOn(api, 'unlinkDocumentVersion').mockResolvedValue(undefined)

    renderPage()
    await findCanvasAndWaitForGraph()

    await user.click(screen.getByRole('button', { name: 'Select Merger_Agreement_2026.pdf' }))
    const details = screen.getByLabelText('Document details')
    await user.click(within(details).getByRole('button', { name: 'Unlink' }))

    await waitFor(() => expect(unlinkSpy).toHaveBeenCalledWith('ws-1', 'doc-b'))
    await waitFor(() => expect(getGraphSpy).toHaveBeenCalledTimes(2))
    expect(await screen.findByText(/3 docs . 2 arrows/)).toBeInTheDocument()
    expect(
      screen.queryByRole('button', {
        name: 'Supersedes: Merger_Agreement_2026.pdf to Merger_Agreement_2024.pdf',
      }),
    ).not.toBeInTheDocument()
  })

  it('exposes live status, reindex, and delete actions on the selected card', async () => {
    const user = userEvent.setup()
    const onReindex = vi.fn()
    const onDeleteDocument = vi.fn()
    const processingUploads = uploads.map((upload) =>
      upload.id === 'doc-c' ? { ...upload, status: 'processing' } : upload,
    )
    const getGraphSpy = vi.mocked(api.getDocumentGraph)
    renderPage(workspace, {
      uploads: processingUploads,
      onReindex,
      onDeleteDocument,
    })
    await findCanvasAndWaitForGraph()
    expect(getGraphSpy).toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: 'Select Board_Resolution.pdf' }))
    const details = await screen.findByLabelText('Document details')
    expect(within(details).getByText('Processing')).toBeInTheDocument()

    await user.click(within(details).getByRole('button', { name: 'Reindex Board_Resolution.pdf' }))
    expect(onReindex).toHaveBeenCalledWith(expect.objectContaining({ id: 'doc-c' }))

    await user.click(within(details).getByRole('button', { name: 'Delete Board_Resolution.pdf' }))
    expect(onDeleteDocument).toHaveBeenCalledWith(expect.objectContaining({ id: 'doc-c' }))
  })

  it('renders a read-only canvas without management tools for a viewer', async () => {
    const user = userEvent.setup()
    const viewerWorkspace: Workspace = {
      ...workspace,
      membership_role: 'viewer',
      can_delete: false,
      can_upload: false,
    }
    renderPage(viewerWorkspace, { canReindex: false })
    await findCanvasAndWaitForGraph()

    expect(screen.queryByRole('toolbar', { name: 'Canvas arrow tools' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Select Board_Resolution.pdf' }))
    const details = await screen.findByLabelText('Document details')
    expect(within(details).queryByRole('button', { name: 'Link' })).not.toBeInTheDocument()
    expect(
      within(details).queryByRole('button', { name: 'Delete Board_Resolution.pdf' }),
    ).not.toBeInTheDocument()
    expect(
      within(details).queryByRole('button', { name: 'Reindex Board_Resolution.pdf' }),
    ).not.toBeInTheDocument()
  })

  it('reloads the canvas immediately when Refresh is clicked without requiring a browser refresh', async () => {
    const user = userEvent.setup()
    const updatedGraph: DocumentGraph = {
      ...graph,
      edges: [
        ...graph.edges,
        makeEdge({
          id: 'rel:rel-2',
          kind: 'relation',
          source_document_id: 'doc-c',
          target_document_id: 'doc-b',
          relation_type: 'REFERENCES',
          relation_id: 'rel-2',
        }),
      ],
    }
    const getGraphSpy = vi
      .spyOn(api, 'getDocumentGraph')
      .mockResolvedValueOnce(graph)
      .mockResolvedValue(updatedGraph)

    renderPage()
    await findCanvasAndWaitForGraph()

    await user.click(screen.getByRole('button', { name: 'Refresh document status' }))

    await waitFor(() => expect(getGraphSpy).toHaveBeenCalledTimes(2))
    expect(await screen.findByText(/3 docs . 4 arrows/)).toBeInTheDocument()
  })
})
