import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import App from './App'
import { writeSessionToken } from './session'
import {
  owner,
  workspace,
  gotoOverview,
  installApi,
  stubViewport,
} from './test/appTestHarness'

describe('app shell', () => {
  it('follows the system theme by default', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    installApi(owner, [workspace])
    const user = userEvent.setup()

    render(<App />)

    await gotoOverview(user)
    expect(document.documentElement.dataset.theme).toBe('light')
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(screen.getByRole('button', { name: /^Theme: system/ }))

    const menu = screen.getByRole('menu', { name: 'Theme' })
    expect(within(menu).getByRole('menuitemradio', { name: 'System' })).toHaveAttribute(
      'aria-checked',
      'true',
    )
  })

  it('applies and remembers an explicit dark choice', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    installApi(owner, [workspace])
    const user = userEvent.setup()

    render(<App />)

    await gotoOverview(user)
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(screen.getByRole('button', { name: /^Theme:/ }))
    await user.click(screen.getByRole('menuitemradio', { name: 'Dark' }))

    expect(document.documentElement.dataset.theme).toBe('dark')
    expect(document.documentElement.style.colorScheme).toBe('dark')
    expect(localStorage.getItem('retriv.theme')).toBe('dark')
  })

  it('keeps the explicit choice when the system says otherwise', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    stubViewport({ prefersDark: true })
    installApi(owner, [workspace])
    const user = userEvent.setup()

    render(<App />)

    await gotoOverview(user)
    expect(document.documentElement.dataset.theme).toBe('dark')

    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(screen.getByRole('button', { name: /^Theme:/ }))
    await user.click(screen.getByRole('menuitemradio', { name: 'Light' }))

    expect(document.documentElement.dataset.theme).toBe('light')
    expect(localStorage.getItem('retriv.theme')).toBe('light')
  })

  it('closes the slide-in navigation with Escape and the backdrop', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    installApi(owner)
    const user = userEvent.setup()

    render(<App />)

    await gotoOverview(user)
    const openNavigation = screen.getByRole('button', { name: 'Open navigation' })
    await user.click(openNavigation)
    expect(screen.getByRole('dialog', { name: 'Primary navigation' })).toBeInTheDocument()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog', { name: 'Primary navigation' })).not.toBeInTheDocument()
    expect(openNavigation).toHaveAttribute('aria-expanded', 'false')

    await user.click(openNavigation)
    await user.click(screen.getByRole('button', { name: 'Close navigation' }))
    expect(screen.queryByRole('dialog', { name: 'Primary navigation' })).not.toBeInTheDocument()
  })
})
