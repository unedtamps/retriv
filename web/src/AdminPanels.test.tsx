import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import App from './App'
import { writeSessionToken } from './session'
import { admin, owner, workspace, gotoOverview, installApi } from './test/appTestHarness'

describe('admin panels', () => {
  it('gives an admin without memberships a platform overview instead of workspace navigation', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('admin-token')
    const fetchMock = installApi(admin, [
      {
        ...workspace,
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

    expect(await screen.findByRole('heading', { name: 'Workspaces', level: 1 })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    expect(screen.queryByRole('button', { name: 'Overview' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Documents' })).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Upload context' })).not.toBeInTheDocument()
    expect(screen.queryByText('Current workspace')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'API keys' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'New workspace' })).toBeInTheDocument()

    const platformSection = screen.getByRole('region', { name: 'All workspaces' })
    expect(within(platformSection).getAllByText('Launch notes').length).toBeGreaterThanOrEqual(1)

    await user.click(
      within(platformSection).getByRole('button', { name: 'View members of Launch notes' }),
    )
    const register = screen.getByRole('dialog', { name: 'Workspace members' })
    expect(within(register).getByText('workspace-owner')).toBeInTheDocument()
    expect(within(register).getByText('owner')).toBeInTheDocument()
    await user.click(within(register).getByRole('button', { name: 'Close Workspace members' }))
    expect(screen.queryByRole('dialog', { name: 'Workspace members' })).not.toBeInTheDocument()

    await user.click(
      within(platformSection).getByRole('button', { name: 'Add a member to Launch notes' }),
    )
    const grant = screen.getByRole('dialog', { name: 'Add a member' })
    expect(await within(grant).findByRole('button', { name: /workspace-owner/ })).toBeInTheDocument()
    expect(within(grant).queryByRole('button', { name: /root/ })).not.toBeInTheDocument()
    expect(within(grant).getByText('1 of 2 users')).toBeInTheDocument()
    await user.click(within(grant).getByRole('button', { name: /workspace-owner/ }))
    expect(within(grant).getByRole('radio', { name: /^viewer$/i })).toHaveAttribute(
      'aria-checked',
      'true',
    )
    await user.click(within(grant).getByRole('radio', { name: /^viewer$/i }))
    expect(within(grant).getByRole('radio', { name: /^viewer$/i })).toHaveAttribute(
      'aria-checked',
      'true',
    )
    expect(within(grant).getByText('workspace-owner → viewer')).toBeInTheDocument()
    await user.click(within(grant).getByRole('button', { name: 'Add member' }))

    expect(
      fetchMock.mock.calls.some(
        ([input, init]) =>
          String(input) === '/v1/admin/workspaces/workspace-1/members/user-second' &&
          init?.method === 'PUT',
      ),
    ).toBe(true)
    expect(
      await screen.findByText('workspace-owner added to Launch notes as viewer.'),
    ).toBeInTheDocument()
    expect(screen.queryByRole('dialog', { name: 'Add a member' })).not.toBeInTheDocument()

    expect(screen.queryByRole('button', { name: 'Show catalogued workspaces' })).not.toBeInTheDocument()
    const navigation = screen.getByRole('navigation', { name: 'Main navigation' })
    expect(within(navigation).getByRole('button', { name: 'All workspaces' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Users' }))
    expect(await screen.findByRole('heading', { name: 'Users', level: 1 })).toBeInTheDocument()
    const directoryTable = screen.getByRole('table', { name: 'User directory' })
    await user.click(
      within(directoryTable).getByRole('button', { name: 'More actions for workspace-owner' }),
    )
    const menu = screen.getByRole('menu', { name: 'Actions for workspace-owner' })
    expect(within(menu).getByText('Reset password')).toBeInTheDocument()
    expect(within(menu).getByText('Delete user')).toBeInTheDocument()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('menu', { name: 'Actions for workspace-owner' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(screen.getByRole('button', { name: 'All workspaces' }))
    expect(await screen.findByRole('heading', { name: 'Workspaces', level: 1 })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    expect(screen.getByRole('button', { name: 'All workspaces' })).toHaveClass('nav-link-active')
  })

  it('opens the help reference from the rail and moves the active mark to it', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    installApi(owner, [workspace])
    const user = userEvent.setup()
    render(<App />)

    await screen.findByRole('heading', { name: 'Launch notes', level: 1 })
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    const navigation = screen.getByRole('navigation', { name: 'Main navigation' })
    await user.click(within(navigation).getByRole('button', { name: 'Help' }))

    expect(await screen.findByRole('heading', { name: 'Help', level: 1 })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'The codes' })).toBeInTheDocument()
    expect(screen.getByText("A document's permanent identifier inside this workspace. Cited in answers.")).toBeInTheDocument()
    expect(window.location.search).toContain('view=help')
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    const reopened = screen.getByRole('navigation', { name: 'Main navigation' })
    expect(within(reopened).getByRole('button', { name: 'Help' })).toHaveClass('nav-link-active')
    expect(within(reopened).getByRole('button', { name: 'Documents' })).not.toHaveClass('nav-link-active')
  })

  it('restores the users view for an admin refreshing the dashboard', async () => {
    window.history.replaceState(null, '', '/dashboard?view=users')
    writeSessionToken('admin-token')
    installApi(admin, [
      {
        ...workspace,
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

    expect(await screen.findByRole('heading', { name: 'Users', level: 1 })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    const navigation = screen.getByRole('navigation', { name: 'Main navigation' })
    expect(within(navigation).getByRole('button', { name: 'Users' })).toHaveClass('nav-link-active')
    expect(window.location.search).toContain('view=users')
  })

  it('changes a member role through the edit dialog with an explicit save', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    const fetchMock = installApi(owner, [workspace], undefined, {}, {}, {
      list: {
        items: [
          {
            user_id: 'member-9',
            username: 'nada',
            role: 'viewer',
            granted_by_user_id: owner.id,
            created_at: '2026-09-23T08:00:00Z',
            updated_at: '2026-09-23T08:00:00Z',
          },
        ],
      },
    })
    const user = userEvent.setup()
    render(<App />)

    expect(await gotoOverview(user)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Manage access' }))
    expect(await screen.findByText('nada')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Change access for nada' })).toBeEnabled()

    await user.click(screen.getByRole('button', { name: 'Change access for nada' }))
    const dialog = screen.getByRole('dialog', { name: 'Change access' })
    expect(within(dialog).getByRole('radio', { name: /^viewer$/i })).toHaveAttribute(
      'aria-checked',
      'true',
    )
    await user.click(within(dialog).getByRole('radio', { name: /^editor$/i }))
    await user.click(within(dialog).getByRole('button', { name: 'Save access' }))

    expect(
      fetchMock.mock.calls.some(
        ([input, init]) =>
          String(input) === '/v1/workspaces/workspace-1/members/member-9' && init?.method === 'PUT',
      ),
    ).toBe(true)
    expect(await screen.findByText('nada is now editor.')).toBeInTheDocument()
    expect(screen.queryByRole('dialog', { name: 'Change access' })).not.toBeInTheDocument()
    const memberRow = screen.getByText('nada').closest('tr')
    if (memberRow === null) throw new Error('member row missing')
    expect(within(memberRow as HTMLElement).getByText('editor')).toBeInTheDocument()
  })
})
