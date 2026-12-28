import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import App from './App'
import { writeSessionToken } from './session'
import type { Workspace } from './types'
import {
  admin,
  owner,
  workspace,
  gotoOverview,
  installApi,
  makeDocument,
} from './test/appTestHarness'

describe('workspace and document pages', () => {
  it('shows workspace capabilities without admin controls to a regular user', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    installApi(owner, [
      workspace,
      {
        ...workspace,
        id: 'workspace-2',
        slug: 'shared-reference',
        name: 'Shared reference',
        membership_role: 'viewer',
        can_upload: false,
        can_manage_members: false,
        can_delete: false,
      },
      {
        ...workspace,
        id: 'workspace-3',
        slug: 'company-catalog',
        name: 'Company catalog',
        membership_role: null,
        can_upload: false,
        can_download: false,
        can_search_context: false,
        can_manage_members: false,
        can_delete: false,
      },
    ])

    const user = userEvent.setup()
    render(<App />)

    expect(await gotoOverview(user)).toBeInTheDocument()
    const workspaceTabs = screen.getByRole('tablist', { name: 'Workspaces' })
    expect(within(workspaceTabs).getByRole('tab', { name: /Launch notes/ })).toHaveAttribute(
      'aria-selected',
      'true',
    )
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    expect(screen.queryByRole('button', { name: 'New workspace' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Users' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Close navigation drawer' }))
    await user.click(screen.getByRole('button', { name: 'Manage access' }))
    expect(await screen.findByRole('heading', { name: 'Members', level: 1 })).toBeInTheDocument()
    expect(screen.getByText('Register of members')).toBeInTheDocument()
  })

  it('offers reindex to an owner on the canvas and updates status', async () => {
    window.history.replaceState(null, '', '/dashboard?view=documents')
    writeSessionToken('member-token')
    const document = makeDocument()
    const fetchMock = installApi(owner, [workspace], undefined, {}, {
      list: { items: [document], total: 1, offset: 0, limit: 50 },
    })
    const user = userEvent.setup()

    render(<App />)

    expect(await screen.findByText('launch-review.pdf')).toBeInTheDocument()
    await user.click(screen.getByText('launch-review.pdf'))
    const details = await screen.findByRole('complementary', { name: 'Document details' })
    expect(within(details).getByText('Ready')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Reindex launch-review.pdf' }))

    const confirm = await screen.findByRole('dialog', { name: 'Reindex this document?' })
    expect(
      within(confirm).getByText(/replaced when the new run finishes/),
    ).toBeInTheDocument()
    expect(fetchMock.mock.calls.filter(([input]) => String(input).includes('/reindex'))).toHaveLength(0)

    await user.click(within(confirm).getByRole('button', { name: 'Reindex document' }))

    expect(
      fetchMock.mock.calls.some(
        ([input, init]) =>
          String(input) === '/v1/workspaces/workspace-1/documents/document-1/reindex' &&
          init?.method === 'POST',
      ),
    ).toBe(true)
    expect(await screen.findByText('launch-review.pdf queued for reindexing.')).toBeInTheDocument()
    await waitFor(() =>
      expect(within(details).getByText('Processing')).toBeInTheDocument(),
    )
  })

  it('hides reindex from an editor who may delete', async () => {
    window.history.replaceState(null, '', '/dashboard?view=documents')
    writeSessionToken('member-token')
    const editorWorkspace = { ...workspace, membership_role: 'editor' as const }
    installApi(owner, [editorWorkspace], undefined, {}, {
      list: {
        items: [
          makeDocument({
            id: 'document-2',
            workspace_id: editorWorkspace.id,
            original_filename: 'editable.pdf',
            size_bytes: 1024,
            sha256: 'b'.repeat(64),
          }),
        ],
        total: 1,
        offset: 0,
        limit: 50,
      },
    })
    const user = userEvent.setup()

    render(<App />)

    expect(await screen.findByText('editable.pdf')).toBeInTheDocument()
    await user.click(screen.getByText('editable.pdf'))
    const details = await screen.findByRole('complementary', { name: 'Document details' })
    expect(within(details).getByRole('button', { name: 'Delete editable.pdf' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Reindex editable.pdf' })).not.toBeInTheDocument()
  })

  it('debounces the search so typing quickly costs one request', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    const hit = {
      document_id: 'document-1',
      workspace_id: workspace.id,
      workspace_name: workspace.name,
      filename: 'quarterly-report.pdf',
      media_type: 'application/pdf',
      size_bytes: 2048,
      status: 'ready',
      row_count: 0,
      created_at: '2026-09-24T08:00:00Z',
    }
    const fetchMock = installApi(owner, [workspace], undefined, {}, {
      search: { items: [hit], total: 1 },
    })
    const user = userEvent.setup()

    render(<App />)

    await gotoOverview(user)
    await user.type(screen.getByLabelText('Search documents'), 'quarterly')

    const searchCalls = () =>
      fetchMock.mock.calls.filter(([input]) => String(input).startsWith('/v1/documents/search')).length

    expect(await screen.findByRole('listbox', { name: 'Document search results' })).toBeInTheDocument()
    await waitFor(() => expect(searchCalls()).toBe(1))
    await new Promise((resolve) => setTimeout(resolve, 600))
    expect(searchCalls()).toBe(1)
  })

  it('searches every readable workspace and jumps to the picked document', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    const targetHit = {
      document_id: 'document-target',
      workspace_id: 'workspace-2',
      workspace_name: 'Read only',
      filename: 'shared-notes.pdf',
      media_type: 'application/pdf',
      size_bytes: 2048,
      status: 'ready',
      row_count: 0,
      created_at: '2026-09-24T08:00:00Z',
    }
    const ownHit = { ...targetHit, document_id: 'document-own', workspace_id: 'workspace-1', workspace_name: 'Launch notes', filename: 'launch-review.pdf' }
    installApi(
      owner,
      [workspace, { ...workspace, id: 'workspace-2', name: 'Read only', membership_role: 'viewer', can_upload: false }],
      undefined,
      {},
      { search: { items: [ownHit, targetHit], total: 2 } },
    )
    const user = userEvent.setup()

    render(<App />)

    await gotoOverview(user)
    await user.type(screen.getByLabelText('Search documents'), 'shared')
    const panel = await screen.findByRole('listbox', { name: 'Document search results' })
    expect(await within(panel).findByText('shared-notes.pdf')).toBeInTheDocument()
    expect(within(panel).getByText('Read only')).toBeInTheDocument()
    expect(within(panel).getByText('Launch notes')).toBeInTheDocument()

    await user.click(within(panel).getByRole('option', { name: /shared-notes\.pdf/ }))

    expect(await screen.findByRole('heading', { name: 'Documents', level: 1 })).toBeInTheDocument()
    expect(window.location.search).toContain('ws=workspace-2')
    expect(window.location.search).toContain('view=documents')
  })

  it('restores the documents view and workspace for a member refreshing the dashboard', async () => {
    window.history.replaceState(null, '', `/dashboard?view=documents&ws=${workspace.id}`)
    writeSessionToken('member-token')
    installApi(owner, [workspace])
    const user = userEvent.setup()
    render(<App />)

    expect(await screen.findByRole('heading', { name: 'Documents', level: 1 })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    const navigation = screen.getByRole('navigation', { name: 'Main navigation' })
    expect(within(navigation).getByRole('button', { name: 'Documents' })).toHaveClass('nav-link-active')
    expect(window.location.search).toContain('view=documents')
    expect(window.location.search).toContain(`ws=${workspace.id}`)
  })

  it('keeps the documents view when switching workspaces', async () => {
    window.history.replaceState(null, '', `/dashboard?view=documents&ws=${workspace.id}`)
    writeSessionToken('member-token')
    installApi(owner, [
      workspace,
      {
        ...workspace,
        id: 'workspace-2',
        name: 'Read only',
        membership_role: 'viewer',
        can_upload: false,
      },
    ])
    const user = userEvent.setup()
    render(<App />)

    expect(await screen.findByRole('heading', { name: 'Documents', level: 1 })).toBeInTheDocument()
    const workspaceTabs = screen.getByRole('tablist', { name: 'Workspaces' })
    await user.click(within(workspaceTabs).getByRole('tab', { name: /Read only/ }))
    expect(await screen.findByRole('heading', { name: 'Documents', level: 1 })).toBeInTheDocument()
    expect(within(workspaceTabs).getByRole('tab', { name: /Read only/ })).toHaveAttribute(
      'aria-selected',
      'true',
    )
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    const navigation = screen.getByRole('navigation', { name: 'Main navigation' })
    expect(within(navigation).getByRole('button', { name: 'Documents' })).toHaveClass('nav-link-active')
    expect(window.location.search).toContain('ws=workspace-2')
  })

  it('ignores an admin-only view in a deep link for a regular user', async () => {
    window.history.replaceState(null, '', `/dashboard?view=users&ws=${workspace.id}`)
    writeSessionToken('member-token')
    installApi(owner, [workspace])
    const user = userEvent.setup()
    render(<App />)

    expect(await screen.findByRole('heading', { name: 'Launch notes', level: 1 })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    const navigation = screen.getByRole('navigation', { name: 'Main navigation' })
    expect(within(navigation).queryByRole('button', { name: 'Users' })).not.toBeInTheDocument()
    expect(window.location.search).toContain('view=overview')
  })

  it('preserves the chosen workspace tab across documents, members, overview, and api keys', async () => {
    window.history.replaceState(null, '', '/dashboard?view=documents')
    writeSessionToken('member-token')
    installApi(owner, [
      workspace,
      { ...workspace, id: 'workspace-2', name: 'Read only', membership_role: 'viewer' },
    ])
    const user = userEvent.setup()

    render(<App />)

    expect(await screen.findByRole('heading', { name: 'Documents', level: 1 })).toBeInTheDocument()
    const workspaceTabs = screen.getByRole('tablist', { name: 'Workspaces' })
    await user.click(within(workspaceTabs).getByRole('tab', { name: /Read only/ }))
    expect(window.location.search).toContain('ws=workspace-2')

    // Navigating to Members preserves the selected workspace tab.
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(screen.getByRole('button', { name: 'Members' }))
    expect(await screen.findByRole('heading', { name: 'Members', level: 1 })).toBeInTheDocument()
    expect(
      within(screen.getByRole('tablist', { name: 'Workspaces' })).getByRole('tab', {
        name: /Read only/,
      }),
    ).toHaveAttribute('aria-selected', 'true')

    // Platform pages hide the workspace tab bar but preserve the workspace selection on return.
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(screen.getByRole('button', { name: 'API keys' }))
    expect(await screen.findByRole('heading', { name: 'API keys', level: 1 })).toBeInTheDocument()
    expect(screen.queryByRole('tablist', { name: 'Workspaces' })).not.toBeInTheDocument()
    expect(window.location.search).toContain('view=api-keys')
    expect(window.location.search).toContain('ws=workspace-2')
  })

  it('lists workspace documents and deletes one after confirmation', async () => {
    window.history.replaceState(null, '', '/dashboard?view=documents')
    writeSessionToken('member-token')
    const deleted: string[] = []
    const document = makeDocument()
    installApi(owner, [workspace], undefined, {}, {
      list: { items: [document], total: 1, offset: 0, limit: 50 },
      deleted,
    })
    const user = userEvent.setup()

    render(<App />)

    expect(await screen.findByText('launch-review.pdf')).toBeInTheDocument()
    await user.click(screen.getByText('launch-review.pdf'))
    const details = await screen.findByRole('complementary', { name: 'Document details' })
    expect(within(details).getByText('Ready')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Delete launch-review.pdf' }))
    expect(screen.getByRole('dialog', { name: /Delete this document/ })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(deleted).toEqual([])
    expect(within(details).getByText('launch-review.pdf')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Delete launch-review.pdf' }))
    await user.click(screen.getByRole('button', { name: 'Delete document' }))

    expect(deleted).toEqual(['document-1'])
    await waitFor(() =>
      expect(screen.queryByText('launch-review.pdf')).not.toBeInTheDocument(),
    )
  })

  it('withholds the delete control from a workspace the role cannot delete in', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    const viewerWorkspace: Workspace = {
      ...workspace,
      id: 'workspace-viewer',
      slug: 'shared-reference',
      name: 'Shared reference',
      membership_role: 'viewer',
      can_upload: false,
      can_search_context: true,
      can_manage_members: false,
      can_delete: false,
    }
    installApi(admin, [viewerWorkspace], undefined, {}, {
      list: {
        items: [
          makeDocument({
            id: 'document-viewer',
            workspace_id: viewerWorkspace.id,
            original_filename: 'shared-notes.pdf',
            size_bytes: 1024,
            sha256: 'b'.repeat(64),
          }),
        ],
        total: 1,
        offset: 0,
        limit: 50,
      },
    })

    render(<App />)
    const user = userEvent.setup()
    expect(await gotoOverview(user, 'Shared reference')).toBeInTheDocument()

    expect(screen.queryByRole('button', { name: 'Delete shared-notes.pdf' })).toBeNull()
  })
})
