import { useEffect, useRef, useState, type MouseEvent, type ReactNode } from 'react'
import {
  ArrowLeftRight,
  Check,
  FileText,
  FileUp,
  HelpCircle,
  KeyRound,
  LayoutGrid,
  LogOut,
  Menu,
  MessageSquare,
  Plus,
  Sparkles,
  Users,
  X,
} from 'lucide-react'
import type { AppRoute, CurrentUser, DashboardView, DocumentSearchHit, Workspace } from '../types'
import type { ProcessingRuns } from '../hooks/useProcessingRuns'
import { ConfirmDialog } from './Dialog'
import { ThemeMenu } from './ThemeMenu'
import { DocumentSearch } from './DocumentSearch'
import { PipelinePopover } from './PipelinePopover'
import { ProcessingNotifications } from './ProcessingNotifications'
import { Avatar } from './ui/Avatar'
import { BrandLockup, BrandMark } from './ui/Brand'
import type { ThemePreference } from '../hooks/useTheme'
import { useIsDesktop } from '../hooks/useIsDesktop'

interface AppShellProps {
  route: AppRoute
  activeView: DashboardView
  onNavigate: (route: AppRoute) => void
  onSelectView: (view: DashboardView) => void
  onSelectWorkspace: (workspaceId: string) => void
  onCreateWorkspace: () => void
  adminMode: boolean
  user: CurrentUser
  workspaces: Workspace[]
  runs: ProcessingRuns
  documentCount: number | null
  selectedWorkspace: Workspace | null
  searchQuery: string
  onSearchQueryChange: (query: string) => void
  onOpenDocument: (hit: DocumentSearchHit) => void
  onUnauthorized: () => void
  onLogout: () => void
  themePreference: ThemePreference
  onThemeChange: (preference: ThemePreference) => void
  children: ReactNode
}

const WORKSPACE_SCOPED_NAV: Array<{ view: DashboardView; label: string; icon: typeof LayoutGrid }> = [
  { view: 'overview', label: 'Overview', icon: LayoutGrid },
  { view: 'documents', label: 'Documents', icon: FileText },
  { view: 'members', label: 'Members', icon: Users },
]

function viewLabel(route: AppRoute, activeView: DashboardView): string {
  if (route === '/upload-context') return 'Upload'
  switch (activeView) {
    case 'chat':
      return 'Chat'
    case 'overview':
      return 'Overview'
    case 'documents':
      return 'Documents'
    case 'members':
      return 'Members'
    case 'api-keys':
      return 'API keys'
    case 'users':
      return 'Users'
    case 'agent-model':
      return 'Agent model'
    case 'help':
      return 'Help'
    case 'admin-overview':
      return 'All workspaces'
  }
}

export function AppShell({
  route,
  activeView,
  onNavigate,
  onSelectView,
  onSelectWorkspace,
  onCreateWorkspace,
  adminMode,
  user,
  workspaces,
  runs,
  documentCount,
  selectedWorkspace,
  searchQuery,
  onSearchQueryChange,
  onOpenDocument,
  onUnauthorized,
  onLogout,
  themePreference,
  onThemeChange,
  children,
}: AppShellProps) {
  const [navigationOpen, setNavigationOpen] = useState(false)
  const [openPopover, setOpenPopover] = useState<'notifications' | 'pipeline' | null>(null)
  const [signOutOpen, setSignOutOpen] = useState(false)
  const [systemDark, setSystemDark] = useState(
    () =>
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-color-scheme: dark)').matches,
  )
  const menuButtonRef = useRef<HTMLButtonElement>(null)
  const drawerCloseButtonRef = useRef<HTMLButtonElement>(null)
  const searchRef = useRef<HTMLInputElement>(null)
  const isDesktop = useIsDesktop()
  const isAdmin = user.role === 'admin'
  const hasMembership = workspaces.some((workspace) => workspace.membership_role !== null)
  const memberWorkspaces = workspaces.filter((workspace) => workspace.membership_role !== null)
  const isChatView = route === '/dashboard' && activeView === 'chat'
  const isWorkspaceScopedView =
    route === '/upload-context' ||
    (route === '/dashboard' &&
      (activeView === 'overview' || activeView === 'documents' || activeView === 'members'))
  const showSearch =
    route === '/dashboard' &&
    !adminMode &&
    activeView !== 'api-keys' &&
    activeView !== 'users' &&
    activeView !== 'agent-model' &&
    activeView !== 'help' &&
    activeView !== 'chat'

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
    const media = window.matchMedia('(prefers-color-scheme: dark)')
    const update = () => setSystemDark(media.matches)
    update()
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [])

  const themeResolved =
    themePreference === 'system' ? (systemDark ? 'dark' : 'light') : themePreference

  useEffect(() => {
    if (!navigationOpen || isDesktop) return

    const previousOverflow = document.body.style.overflow
    const menuButton = menuButtonRef.current
    document.body.style.overflow = 'hidden'
    drawerCloseButtonRef.current?.focus()

    function closeOnEscape(event: KeyboardEvent) {
      if (event.key === 'Escape') setNavigationOpen(false)
    }

    window.addEventListener('keydown', closeOnEscape)
    return () => {
      document.body.style.overflow = previousOverflow
      window.removeEventListener('keydown', closeOnEscape)
      window.requestAnimationFrame(() => menuButton?.focus())
    }
  }, [navigationOpen, isDesktop])

  useEffect(() => {
    function focusSearch(event: KeyboardEvent) {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        searchRef.current?.focus()
      }
    }
    window.addEventListener('keydown', focusSearch)
    return () => window.removeEventListener('keydown', focusSearch)
  }, [])

  function navigateFromNav(event: MouseEvent<HTMLAnchorElement>, destination: AppRoute) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    setNavigationOpen(false)
    onNavigate(destination)
  }

  function selectView(view: DashboardView) {
    setNavigationOpen(false)
    onSelectView(view)
  }

  function selectWorkspace(workspaceId: string) {
    setNavigationOpen(false)
    onSelectWorkspace(workspaceId)
  }

  const currentLabel = viewLabel(route, activeView)

  return (
    <div className="min-h-svh text-ink">
      <a href="#main-content" className="skip-link">
        Skip to content
      </a>

      {/* Full-width sticky top bar with honest scope breadcrumb */}
      <header className="sticky top-0 z-30 flex h-14 items-center gap-3 border-b border-line bg-surface px-4 lg:px-5">
        {!isDesktop ? (
          <button
            ref={menuButtonRef}
            type="button"
            className="btn-icon"
            aria-label={navigationOpen ? 'Navigation open' : 'Open navigation'}
            aria-controls="primary-navigation"
            aria-expanded={navigationOpen}
            onClick={() => setNavigationOpen(true)}
          >
            <Menu aria-hidden="true" size={18} />
          </button>
        ) : null}

        <div className="flex min-w-0 items-center gap-2.5">
          <BrandMark />
          <span className="text-sm font-semibold tracking-[-0.02em] text-ink">Retriv</span>
          <span className="text-line-strong" aria-hidden="true">
            /
          </span>
          {isChatView ? (
            <div className="flex min-w-0 items-center gap-2">
              <span className="truncate text-sm font-medium text-ink">Chat</span>
              <span className="stamp hidden sm:inline-flex">
                {memberWorkspaces.length > 1
                  ? `All workspaces (${memberWorkspaces.length})`
                  : selectedWorkspace?.name ?? 'All workspaces'}
              </span>
            </div>
          ) : isWorkspaceScopedView && !adminMode ? (
            <div className="flex min-w-0 items-center gap-2 text-sm">
              <span className="truncate font-medium text-ink">
                {selectedWorkspace?.name ?? 'Select a workspace'}
              </span>
              <span className="hidden text-line-strong sm:inline" aria-hidden="true">
                /
              </span>
              <span className="hidden truncate text-ink-muted sm:inline">{currentLabel}</span>
            </div>
          ) : (
            <span className="truncate text-sm font-medium text-ink">{currentLabel}</span>
          )}
        </div>

        <div className="ml-auto flex shrink-0 items-center gap-1.5">
          {showSearch ? (
            <DocumentSearch
              value={searchQuery}
              onChange={onSearchQueryChange}
              onOpenDocument={onOpenDocument}
              onUnauthorized={onUnauthorized}
              inputRef={searchRef}
            />
          ) : null}
          <PipelinePopover
            runs={runs}
            workspaceId={isChatView ? null : (selectedWorkspace?.id ?? null)}
            open={openPopover === 'pipeline'}
            onOpenChange={(open) => setOpenPopover(open ? 'pipeline' : null)}
          />
          <ProcessingNotifications
            workspaces={workspaces}
            runs={runs}
            open={openPopover === 'notifications'}
            onOpenChange={(open) => setOpenPopover(open ? 'notifications' : null)}
          />
        </div>
      </header>

      {/* Mobile backdrop */}
      {!isDesktop && navigationOpen ? (
        <button
          type="button"
          className="fixed inset-0 z-40 cursor-pointer bg-scrim backdrop-blur-[1px]"
          aria-label="Close navigation"
          onClick={() => setNavigationOpen(false)}
        />
      ) : null}

      {/* Edge-docked left sidebar (desktop) / slide-out drawer (mobile) */}
      <div
        id="primary-navigation"
        role={isDesktop ? undefined : 'dialog'}
        aria-label={isDesktop ? undefined : 'Primary navigation'}
        aria-modal={isDesktop ? undefined : true}
        aria-hidden={isDesktop ? undefined : !navigationOpen}
        inert={isDesktop ? undefined : !navigationOpen}
        className={
          isDesktop
            ? 'fixed bottom-0 left-0 top-14 z-20 flex w-[14.75rem] flex-col border-r border-line bg-sunken'
            : `fixed inset-y-0 left-0 z-50 flex w-80 max-w-[88vw] flex-col border-r border-line bg-surface shadow-raised transition-transform duration-200 ${
                navigationOpen ? 'translate-x-0' : '-translate-x-full'
              }`
        }
      >
        <SidebarNavigation
          route={route}
          activeView={activeView}
          user={user}
          isAdmin={isAdmin}
          hasMembership={hasMembership}
          adminMode={adminMode}
          isDesktop={isDesktop}
          workspaces={workspaces}
          memberWorkspaces={memberWorkspaces}
          documentCount={documentCount}
          selectedWorkspace={selectedWorkspace}
          onSelectWorkspace={selectWorkspace}
          onSelectView={selectView}
          onNavigate={navigateFromNav}
          onCreateWorkspace={() => {
            setNavigationOpen(false)
            onCreateWorkspace()
          }}
          onClose={() => setNavigationOpen(false)}
          closeButtonRef={isDesktop ? undefined : drawerCloseButtonRef}
          onRequestSignOut={() => setSignOutOpen(true)}
          themePreference={themePreference}
          themeResolved={themeResolved}
          onThemeChange={onThemeChange}
        />
      </div>

      {/* Main work area */}
      <div className="lg:pl-[14.75rem]">
        <main id="main-content" inert={!isDesktop && navigationOpen}>
          {children}
        </main>
      </div>

      <ConfirmDialog
        open={signOutOpen}
        title="Sign out of Retriv?"
        description="Your session ends in this tab. Unsaved work in an open form is lost, and you will need to sign in again to reach the dashboard."
        confirmLabel="Sign out"
        destructive
        onClose={() => setSignOutOpen(false)}
        onConfirm={onLogout}
      />
    </div>
  )
}

interface SidebarNavigationProps {
  route: AppRoute
  activeView: DashboardView
  user: CurrentUser
  isAdmin: boolean
  hasMembership: boolean
  adminMode: boolean
  isDesktop: boolean
  workspaces: Workspace[]
  memberWorkspaces: Workspace[]
  documentCount: number | null
  selectedWorkspace: Workspace | null
  onSelectWorkspace: (workspaceId: string) => void
  onSelectView: (view: DashboardView) => void
  onNavigate: (event: MouseEvent<HTMLAnchorElement>, destination: AppRoute) => void
  onCreateWorkspace: () => void
  onClose: () => void
  closeButtonRef?: React.RefObject<HTMLButtonElement | null>
  onRequestSignOut: () => void
  themePreference: ThemePreference
  themeResolved: 'light' | 'dark'
  onThemeChange: (preference: ThemePreference) => void
}

function SidebarNavigation({
  route,
  activeView,
  user,
  isAdmin,
  hasMembership,
  adminMode,
  isDesktop,
  workspaces,
  memberWorkspaces,
  documentCount,
  selectedWorkspace,
  onSelectWorkspace,
  onSelectView,
  onNavigate,
  onCreateWorkspace,
  onClose,
  closeButtonRef,
  onRequestSignOut,
  themePreference,
  themeResolved,
  onThemeChange,
}: SidebarNavigationProps) {
  const chatActive = route === '/dashboard' && activeView === 'chat'

  return (
    <>
      {!isDesktop ? (
        <div className="flex items-center gap-3 border-b border-line px-4 py-4">
          <BrandLockup />
          {closeButtonRef === undefined ? null : (
            <button
              ref={closeButtonRef}
              type="button"
              className="btn-icon ml-auto"
              aria-label="Close navigation drawer"
              onClick={onClose}
            >
              <X aria-hidden="true" size={18} />
            </button>
          )}
        </div>
      ) : null}

      <nav className="min-h-0 flex-1 overflow-y-auto px-3 py-3.5" aria-label="Main navigation">
        {/* Global cross-workspace section (above Workspace Switcher) */}
        {!adminMode && hasMembership ? (
          <div className="pb-3.5">
            <button
              type="button"
              className={`nav-link w-full justify-start ${chatActive ? 'nav-link-active' : ''}`}
              aria-current={chatActive ? 'page' : undefined}
              onClick={() => onSelectView('chat')}
            >
              <MessageSquare aria-hidden="true" size={15} />
              <span>Chat</span>
              {memberWorkspaces.length > 1 ? (
                <span
                  aria-hidden="true"
                  className="ml-auto font-mono text-[0.625rem] uppercase tracking-[0.04em] text-ink-faint"
                >
                  All
                </span>
              ) : null}
            </button>
          </div>
        ) : null}

        {/* Workspace-scoped section anchored by the Workspace Switcher */}
        {adminMode ? null : (
          <div className={hasMembership ? 'border-t border-line pt-3.5' : undefined}>
            <p className="px-2.5 eyebrow">Workspace</p>
            <div className="mt-1.5">
              <WorkspaceSwitcher
                workspaces={memberWorkspaces}
                selectedWorkspace={selectedWorkspace}
                onSelect={onSelectWorkspace}
              />
            </div>

            <ul className="mt-2 space-y-0.5">
              {WORKSPACE_SCOPED_NAV.map((item) => {
                const active = route === '/dashboard' && item.view === activeView
                const Icon = item.icon
                return (
                  <li key={item.view}>
                    <button
                      type="button"
                      className={`nav-link w-full justify-start ${active ? 'nav-link-active' : ''}`}
                      aria-current={active ? 'page' : undefined}
                      onClick={() => onSelectView(item.view)}
                    >
                      <Icon aria-hidden="true" size={15} />
                      {item.label}
                      {item.view === 'documents' && documentCount !== null ? (
                        <span
                          aria-hidden="true"
                          className="ml-auto font-mono text-[0.68rem] text-ink-faint"
                        >
                          {documentCount}
                        </span>
                      ) : null}
                    </button>
                  </li>
                )
              })}
              <li>
                <a
                  className={route === '/upload-context' ? 'nav-link nav-link-active' : 'nav-link'}
                  href="/upload-context"
                  aria-label="Upload context"
                  aria-current={route === '/upload-context' ? 'page' : undefined}
                  onClick={(event) => onNavigate(event, '/upload-context')}
                >
                  <FileUp aria-hidden="true" size={15} />
                  Upload
                </a>
              </li>
              {isAdmin ? (
                <li>
                  <button
                    type="button"
                    className="nav-link w-full justify-start"
                    onClick={onCreateWorkspace}
                  >
                    <Plus aria-hidden="true" size={15} />
                    New workspace
                  </button>
                </li>
              ) : null}
            </ul>
          </div>
        )}

        <div className={adminMode ? undefined : 'mt-5 border-t border-line pt-3.5'}>
          <p className="px-2.5 eyebrow">Platform</p>
          <ul className="mt-1.5 space-y-0.5">
            {adminMode ? null : (
              <li>
                <button
                  type="button"
                  className={`nav-link w-full justify-start ${
                    activeView === 'api-keys' && route === '/dashboard' ? 'nav-link-active' : ''
                  }`}
                  aria-current={
                    activeView === 'api-keys' && route === '/dashboard' ? 'page' : undefined
                  }
                  onClick={() => onSelectView('api-keys')}
                >
                  <KeyRound aria-hidden="true" size={15} />
                  API keys
                </button>
              </li>
            )}
            {isAdmin ? (
              <li>
                <button
                  type="button"
                  className={`nav-link w-full justify-start ${
                    activeView === 'users' && route === '/dashboard' ? 'nav-link-active' : ''
                  }`}
                  aria-current={
                    activeView === 'users' && route === '/dashboard' ? 'page' : undefined
                  }
                  onClick={() => onSelectView('users')}
                >
                  <Users aria-hidden="true" size={15} />
                  Users
                </button>
              </li>
            ) : null}
            {isAdmin ? (
              <li>
                <button
                  type="button"
                  className={`nav-link w-full justify-start ${
                    activeView === 'agent-model' && route === '/dashboard' ? 'nav-link-active' : ''
                  }`}
                  aria-current={
                    activeView === 'agent-model' && route === '/dashboard' ? 'page' : undefined
                  }
                  onClick={() => onSelectView('agent-model')}
                >
                  <Sparkles aria-hidden="true" size={15} />
                  Agent model
                </button>
              </li>
            ) : null}
            <li>
              <button
                type="button"
                className={`nav-link w-full justify-start ${
                  activeView === 'help' && route === '/dashboard' ? 'nav-link-active' : ''
                }`}
                aria-current={activeView === 'help' && route === '/dashboard' ? 'page' : undefined}
                onClick={() => onSelectView('help')}
              >
                <HelpCircle aria-hidden="true" size={15} />
                Help
              </button>
            </li>
          </ul>
        </div>

        {adminMode ? (
          <div className="mt-5 border-t border-line pt-3.5">
            <div className="flex items-center justify-between px-2.5">
              <p className="eyebrow">Workspaces</p>
              <span className="font-mono text-[0.65rem] text-ink-faint">{workspaces.length}</span>
            </div>
            <button
              type="button"
              className={`nav-link mt-1.5 w-full justify-start ${
                route === '/dashboard' && activeView === 'admin-overview' ? 'nav-link-active' : ''
              }`}
              aria-current={
                route === '/dashboard' && activeView === 'admin-overview' ? 'page' : undefined
              }
              onClick={() => onSelectView('admin-overview')}
            >
              <LayoutGrid aria-hidden="true" size={15} />
              All workspaces
            </button>
            <button
              type="button"
              className="nav-link mt-1 w-full justify-start"
              onClick={onCreateWorkspace}
            >
              <Plus aria-hidden="true" size={15} />
              New workspace
            </button>
          </div>
        ) : null}
      </nav>

      {/* Account, theme, and sign-out footer */}
      <div className="border-t border-line p-3">
        <div className="flex items-center gap-2.5 px-1">
          <Avatar name={user.username} seed={user.id} size="sm" />
          <div className="min-w-0">
            <p className="truncate text-[0.8125rem] font-medium text-ink">{user.username}</p>
            <p className="font-mono text-[0.65rem] capitalize text-ink-muted">{user.role}</p>
          </div>
          <div className="ml-auto flex items-center gap-0.5">
            <ThemeMenu
              preference={themePreference}
              resolved={themeResolved}
              onSelect={onThemeChange}
            />
            <button
              type="button"
              className="btn-icon h-8 w-8 border-transparent bg-transparent"
              aria-label="Sign out"
              onClick={onRequestSignOut}
            >
              <LogOut aria-hidden="true" size={15} />
            </button>
          </div>
        </div>
      </div>
    </>
  )
}

interface WorkspaceSwitcherProps {
  workspaces: Workspace[]
  selectedWorkspace: Workspace | null
  onSelect: (workspaceId: string) => void
}

function WorkspaceSwitcher({
  workspaces,
  selectedWorkspace,
  onSelect,
}: WorkspaceSwitcherProps) {
  const [open, setOpen] = useState(false)
  const containerRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return

    function closeOnEscape(event: KeyboardEvent) {
      if (event.key === 'Escape') setOpen(false)
    }
    function closeOnPointerDown(event: PointerEvent) {
      if (containerRef.current?.contains(event.target as Node)) return
      setOpen(false)
    }

    window.addEventListener('keydown', closeOnEscape)
    document.addEventListener('pointerdown', closeOnPointerDown)
    return () => {
      window.removeEventListener('keydown', closeOnEscape)
      document.removeEventListener('pointerdown', closeOnPointerDown)
    }
  }, [open])

  const canOpen = workspaces.length > 0

  return (
    <div ref={containerRef} className="relative">
      <button
        type="button"
        className="flex w-full items-center gap-2.5 rounded-control border border-line bg-surface px-2.5 py-2 text-left transition-colors hover:border-line-strong focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
        aria-haspopup={canOpen ? 'menu' : undefined}
        aria-expanded={canOpen ? open : undefined}
        aria-label={`Current workspace ${selectedWorkspace?.name ?? 'none'}, switch workspace`}
        disabled={!canOpen}
        onClick={() => setOpen((current) => !current)}
      >
        <Avatar
          name={selectedWorkspace?.name ?? 'Retriv'}
          seed={selectedWorkspace?.id ?? 'retriv'}
          size="xs"
        />
        <span className="min-w-0 flex-1">
          <span className="block truncate text-[0.8125rem] font-medium text-ink">
            {selectedWorkspace?.name ?? 'No workspace'}
          </span>
          <span className="block font-mono text-[0.625rem] text-ink-faint">
            {selectedWorkspace?.membership_role ?? 'Not assigned'}
          </span>
        </span>
        {canOpen ? (
          <ArrowLeftRight
            aria-hidden="true"
            className={`shrink-0 transition-all duration-200 ${
              open ? 'rotate-90 text-accent' : 'text-ink-faint'
            }`}
            size={13}
          />
        ) : null}
      </button>

      {open && canOpen ? (
        <div
          role="menu"
          aria-label="Switch workspace"
          className="popover-enter absolute inset-x-0 top-[calc(100%+6px)] z-40 overflow-hidden rounded-control border border-line bg-surface py-1 shadow-raised"
        >
          {workspaces.map((workspace) => {
            const active = workspace.id === selectedWorkspace?.id
            return (
              <button
                key={workspace.id}
                type="button"
                role="menuitemradio"
                aria-checked={active}
                className={`flex w-full items-center gap-2.5 px-2.5 py-2 text-left text-sm transition-colors hover:bg-sunken ${
                  active ? 'font-semibold text-ink' : 'text-ink-muted'
                }`}
                aria-label={`Switch to ${workspace.name}`}
                onClick={() => {
                  setOpen(false)
                  onSelect(workspace.id)
                }}
              >
                <Avatar name={workspace.name} seed={workspace.id} size="xs" />
                <span className="min-w-0 flex-1 truncate">{workspace.name}</span>
                <span className="shrink-0 font-mono text-[0.6rem] text-ink-faint">
                  {workspace.membership_role}
                </span>
                {active ? <Check aria-hidden="true" size={13} /> : null}
              </button>
            )
          })}
        </div>
      ) : null}
    </div>
  )
}
