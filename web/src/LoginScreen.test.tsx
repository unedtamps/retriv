import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import App from './App'
import { readSession, readSessionToken, writeSession, writeSessionToken } from './session'
import {
  admin,
  owner,
  workspace,
  gotoOverview,
  json,
  installApi,
  signIn,
} from './test/appTestHarness'

describe('login and session handling', () => {
  it('creates the first administrator when the deployment has no admin', async () => {
    window.history.replaceState(null, '', '/')
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/v1/setup/status') {
        return json({ needs_admin: true, setup_allowed: true })
      }
      if (url === '/v1/setup/admin') {
        expect(init?.method).toBe('POST')
        return json(
          {
            access_token: 'setup-token',
            token_type: 'bearer',
            expires_in: 3600,
            refresh_token: `rt_${'c'.repeat(43)}`,
            refresh_expires_in: 2592000,
          },
          201,
        )
      }
      if (url === '/v1/auth/me') return json(admin)
      if (url.startsWith('/v1/workspaces?')) {
        return json({ items: [workspace], total: 1, offset: 0, limit: 100 })
      }
      if (url.startsWith(`/v1/workspaces/${workspace.id}/documents`)) {
        return json({ items: [], total: 0, offset: 0, limit: 50 })
      }
      if (url.startsWith('/v1/processing/runs')) {
        return json({ items: [], total: 0 })
      }
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const user = userEvent.setup()

    render(<App />)

    expect(
      await screen.findByRole('heading', { name: 'Create the first administrator' }),
    ).toBeInTheDocument()
    await user.type(await screen.findByLabelText('Username'), 'root')
    await user.type(await screen.findByLabelText('Password'), 'setup-password-123')
    await user.type(screen.getByLabelText('Confirm password'), 'setup-password-123')
    await user.click(screen.getByRole('button', { name: 'Create administrator' }))

    expect(await screen.findByRole('heading', { name: 'Launch notes', level: 1 })).toBeInTheDocument()
    expect(readSessionToken()).toBe('setup-token')
  })

  it('lands on the governance dashboard after login and sends the session token', async () => {
    window.history.replaceState(null, '', '/')
    const fetchMock = installApi()
    const user = userEvent.setup()

    render(<App />)

    await signIn(user, 'admin')

    expect(await screen.findByRole('heading', { name: 'Launch notes', level: 1 })).toBeInTheDocument()
    expect(window.location.search).toContain('view=overview')
    expect(window.location.pathname).toBe('/dashboard')
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    expect(screen.getByRole('button', { name: 'New workspace' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Users' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Close navigation drawer' }))
    expect(readSessionToken()).toBe('signed-token')
    const meCall = fetchMock.mock.calls.find(([input]) => String(input) === '/v1/auth/me')
    if (meCall === undefined) throw new Error('Expected a current-user request')
    const headers = meCall[1]?.headers
    if (!(headers instanceof Headers)) throw new Error('Expected request headers')
    expect(headers.get('Authorization')).toBe('Bearer signed-token')
  })

  it('clears an expired session and returns to sign in', async () => {
    writeSessionToken('expired-token')
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/v1/setup/status') {
        return json({ needs_admin: false, setup_allowed: true })
      }
      if (url === '/v1/auth/me') return json({ detail: 'Invalid or expired token' }, 401)
      if (url.startsWith('/v1/workspaces?')) {
        return json({ items: [], total: 0, offset: 0, limit: 100 })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))

    render(<App />)

    expect(await screen.findByRole('button', { name: 'Continue' })).toBeInTheDocument()
    await waitFor(() => expect(readSessionToken()).toBeNull())
  })

  it('renews an expired access token instead of signing the user out', async () => {
    writeSession({ accessToken: 'stale-token', refreshToken: `rt_${'z'.repeat(43)}` })
    const fetchMock = installApi(owner, [workspace], undefined, {}, {}, {}, {
      meFirst: 'expired',
    })

    render(<App />)

    expect(await screen.findByRole('button', { name: 'Open navigation' })).toBeInTheDocument()
    expect(fetchMock.refreshes).toHaveLength(1)
    expect(screen.queryByRole('button', { name: 'Continue' })).not.toBeInTheDocument()

    const meCalls = fetchMock.mock.calls.filter(([input]) => String(input) === '/v1/auth/me')
    expect(meCalls).toHaveLength(2)
    const retried = new Headers(meCalls[1][1]?.headers)
    expect(retried.get('Authorization')).toBe('Bearer refreshed-token')
    expect(readSession()?.accessToken).toBe('refreshed-token')
  })

  it('shares one renewal between requests refused at the same time', async () => {
    writeSession({ accessToken: 'stale-token', refreshToken: `rt_${'y'.repeat(43)}` })
    const fetchMock = installApi(owner, [workspace], undefined, {}, {}, {}, {
      meFirst: 'expired',
    })

    render(<App />)

    await screen.findByRole('button', { name: 'Open navigation' })
    const workspaceCalls = fetchMock.mock.calls.filter(([input]) =>
      String(input).startsWith('/v1/workspaces?'),
    )
    const staleCalls = workspaceCalls.filter(
      ([, init]) => new Headers(init?.headers).get('Authorization') === 'Bearer stale-token',
    )
    expect(staleCalls.length).toBeGreaterThan(0)
    expect(fetchMock.refreshes).toHaveLength(1)
  })

  it('returns to sign in when the session cannot be renewed', async () => {
    writeSession({ accessToken: 'stale-token', refreshToken: `rt_${'x'.repeat(43)}` })
    installApi(owner, [workspace], undefined, {}, {}, {}, { meFirst: 'expired', refresh: 'rejected' })

    render(<App />)

    expect(await screen.findByRole('button', { name: 'Continue' })).toBeInTheDocument()
    expect(readSessionToken()).toBeNull()
  })

  it('revokes the session on the server when signing out', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSession({ accessToken: 'member-token', refreshToken: `rt_${'w'.repeat(43)}` })
    const fetchMock = installApi(owner, [workspace])
    const user = userEvent.setup()

    render(<App />)

    await gotoOverview(user)
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(screen.getByRole('button', { name: 'Sign out' }))
    const dialog = await screen.findByRole('dialog', { name: 'Sign out of Retriv?' })
    await user.click(within(dialog).getByRole('button', { name: 'Sign out' }))

    await waitFor(() => expect(readSessionToken()).toBeNull())
    expect(await screen.findByRole('button', { name: 'Continue' })).toBeInTheDocument()
    expect(fetchMock.logouts).toHaveLength(1)
    expect(JSON.parse(fetchMock.logouts[0])).toEqual({ refresh_token: `rt_${'w'.repeat(43)}` })
  })

  it('asks before signing out and only ends the session on confirm', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    installApi(owner)
    const user = userEvent.setup()

    render(<App />)

    await gotoOverview(user)
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(screen.getByRole('button', { name: 'Sign out' }))

    const dialog = screen.getByRole('dialog', { name: 'Sign out of Retriv?' })
    expect(dialog).toBeInTheDocument()
    expect(
      within(dialog).getByText(/Your session ends in this tab\. Unsaved work is lost\./),
    ).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('dialog', { name: 'Sign out of Retriv?' })).not.toBeInTheDocument()
    expect(readSessionToken()).toBe('member-token')
    expect(window.location.pathname).toBe('/dashboard')

    await user.click(screen.getByRole('button', { name: 'Sign out' }))
    await user.click(
      within(screen.getByRole('dialog', { name: 'Sign out of Retriv?' })).getByRole('button', {
        name: 'Sign out',
      }),
    )
    await waitFor(() => expect(readSessionToken()).toBeNull())
    expect(await screen.findByRole('button', { name: 'Continue' })).toBeInTheDocument()
  })
})
