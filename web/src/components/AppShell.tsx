import { useEffect, useRef, useState, type MouseEvent, type ReactNode } from 'react'
import {
  Check,
  ChevronDown,
  FileText,
  FileUp,
  HelpCircle,
  KeyRound,
  LayoutGrid,
  LogOut,
  Menu,
  MessageSquare,
  PanelLeft,
  Plus,
  Sparkles,
  SquarePen,
  Trash2,
  Users,
  X,
} from 'lucide-react'
import type { AppRoute, CurrentUser, DashboardView, DocumentSearchHit, Workspace } from '../types'
import type { AgentConversation } from '../hooks/useAgentConversation'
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

const DESKTOP_SIDEBAR_KEY = 'retriv.sidebar'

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
  conversation?: AgentConversation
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
  conversation,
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
  const [desktopSidebarOpen, setDesktopSidebarOpen] = useState(() => {
    if (typeof localStorage === 'undefined') return true
    return localStorage.getItem(DESKTOP_SIDEBAR_KEY) !== 'collapsed'
  })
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
    if (typeof localStorage === 'undefined') return
    localStorage.setItem(DESKTOP_SIDEBAR_KEY, desktopSidebarOpen ? 'open' : 'collapsed')
  }, [desktopSidebarOpen])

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

  function startNewChat() {
    conversation?.newConversation()
    selectView('chat')
  }

  function openSession(sessionId: string) {
    conversation?.selectSession(sessionId)
    selectView('chat')
  }

  const currentLabel = viewLabel(route, activeView)
  const sidebarVisibleOnDesktop = isDesktop && desktopSidebarOpen

  return (
    <div className="min-h-svh bg-paper text-ink">
      <a href="#main-content" className="skip-link">
        Skip to content
      </a>

      {/* Mobile backdrop */}
      {!isDesktop && navigationOpen ? (
        <button
          type="button"
          className="fixed inset-0 z-40 cursor-pointer bg-scrim backdrop-blur-[1px]"
          aria-label="Close navigation"
          onClick={() => setNavigationOpen(false)}
        />
      ) : null}

      {/* Unified collapsible left sidebar (desktop) / slide-out drawer (mobile) */}
      {!isDesktop || desktopSidebarOpen ? (
        <aside
          id="primary-navigation"
          role={isDesktop ? undefined : 'dialog'}
          aria-label={isDesktop ? 'Sidebar' : 'Primary navigation'}
          aria-modal={isDesktop ? undefined : true}
          aria-hidden={isDesktop ? undefined : !navigationOpen}
          inert={isDesktop ? undefined : !navigationOpen}
          className={
            isDesktop
              ? 'fixed inset-y-0 left-0 z-30 flex w-64 flex-col border-r border-line bg-sunken'
              : `fixed inset-y-0 left-0 z-50 flex w-72 max-w-[86vw] flex-col border-r border-line bg-sunken shadow-raised transition-transform duration-200 ${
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
            conversation={conversation}
            onSelectWorkspace={selectWorkspace}
            onSelectView={selectView}
            onNavigate={navigateFromNav}
            onCreateWorkspace={() => {
              setNavigationOpen(false)
              onCreateWorkspace()
            }}
            onNewChat={startNewChat}
            onSelectSession={openSession}
            onClose={() => setNavigationOpen(false)}
            onCollapseDesktop={() => setDesktopSidebarOpen(false)}
            closeButtonRef={isDesktop ? undefined : drawerCloseButtonRef}
            onRequestSignOut={() => setSignOutOpen(true)}
            themePreference={themePreference}
            themeResolved={themeResolved}
            onThemeChange={onThemeChange}
          />
        </aside>
      ) : null}

      {/* Main work column */}
      <div
        className={`min-h-svh transition-[padding] duration-200 ${
          sidebarVisibleOnDesktop ? 'lg:pl-64' : ''
        }`}
      >
        {/* Quiet top bar */}
        <header
          className={`sticky top-0 z-20 flex h-[3.25rem] items-center gap-2.5 bg-paper/90 px-4 backdrop-blur-sm lg:px-5 ${
            isChatView ? '' : 'border-b border-line'
          }`}
        >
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
              <Menu aria-hidden="true" size={18} strokeWidth={1.65} />
            </button>
          ) : !desktopSidebarOpen ? (
            <div className="flex items-center gap-1">
              <button
                type="button"
                className="btn-icon"
                aria-label="Show sidebar"
                title="Open sidebar"
                onClick={() => setDesktopSidebarOpen(true)}
              >
                <PanelLeft aria-hidden="true" size={18} strokeWidth={1.65} />
              </button>
              {!adminMode && hasMembership && conversation !== undefined ? (
                <button
                  type="button"
                  className="btn-icon"
                  aria-label="New chat"
                  title="New chat"
                  onClick={startNewChat}
                >
                  <SquarePen aria-hidden="true" size={17} strokeWidth={1.65} />
                </button>
              ) : null}
            </div>
          ) : null}

          <div className="flex min-w-0 items-center gap-2">
            {!sidebarVisibleOnDesktop ? (
              <>
                <BrandMark />
                <span className="text-sm font-semibold tracking-[-0.02em] text-ink">Retriv</span>
                <span className="text-line-strong" aria-hidden="true">
                  /
                </span>
              </>
            ) : null}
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
  conversation?: AgentConversation
  onSelectWorkspace: (workspaceId: string) => void
  onSelectView: (view: DashboardView) => void
  onNavigate: (event: MouseEvent<HTMLAnchorElement>, destination: AppRoute) => void
  onCreateWorkspace: () => void
  onNewChat: () => void
  onSelectSession: (sessionId: string) => void
  onClose: () => void
  onCollapseDesktop: () => void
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
  conversation,
  onSelectWorkspace,
  onSelectView,
  onNavigate,
  onCreateWorkspace,
  onNewChat,
  onSelectSession,
  onClose,
  onCollapseDesktop,
  closeButtonRef,
  onRequestSignOut,
  themePreference,
  themeResolved,
  onThemeChange,
}: SidebarNavigationProps) {
  const chatActive = route === '/dashboard' && activeView === 'chat'
  const orderedSessions =
    conversation === undefined
      ? []
      : [...conversation.sessions].sort((a, b) => (a.updatedAt < b.updatedAt ? 1 : -1))

  return (
    <>
      {/* Sidebar header (Brand + Collapse/Close) */}
      <div className="flex h-[3.25rem] shrink-0 items-center justify-between px-3.5">
        <BrandLockup />
        {isDesktop ? (
          <button
            type="button"
            className="btn-icon"
            aria-label="Collapse sidebar"
            title="Collapse sidebar"
            onClick={onCollapseDesktop}
          >
            <PanelLeft aria-hidden="true" size={17} strokeWidth={1.65} />
          </button>
        ) : closeButtonRef === undefined ? null : (
          <button
            ref={closeButtonRef}
            type="button"
            className="btn-icon"
            aria-label="Close navigation drawer"
            onClick={onClose}
          >
            <X aria-hidden="true" size={18} strokeWidth={1.65} />
          </button>
        )}
      </div>

      <nav className="min-h-0 flex-1 overflow-y-auto px-2.5 py-2" aria-label="Main navigation">
        {/* Global cross-workspace chat section */}
        {!adminMode && hasMembership ? (
          <div className="space-y-0.5 pb-3">
            {isDesktop && conversation !== undefined ? (
              <button
                type="button"
                className="nav-link w-full justify-start text-ink"
                onClick={onNewChat}
              >
                <SquarePen aria-hidden="true" size={17} strokeWidth={1.65} />
                <span>New chat</span>
              </button>
            ) : null}
            <button
              type="button"
              className={`nav-link w-full justify-start ${chatActive ? 'nav-link-active' : ''}`}
              aria-current={chatActive ? 'page' : undefined}
              onClick={() => onSelectView('chat')}
            >
              <MessageSquare aria-hidden="true" size={17} strokeWidth={1.65} />
              <span>Chat</span>
              {memberWorkspaces.length > 1 ? (
                <span
                  aria-hidden="true"
                  className="ml-auto text-[0.6875rem] font-normal text-ink-faint"
                >
                  All
                </span>
              ) : null}
            </button>
          </div>
        ) : null}

        {/* Workspace-scoped section anchored by ghost Workspace Switcher */}
        {adminMode ? null : (
          <div className={hasMembership ? 'border-t border-line pt-3' : undefined}>
            <p className="px-2.5 text-xs font-medium text-ink-faint">Workspace</p>
            <div className="mt-1">
              <WorkspaceSwitcher
                workspaces={memberWorkspaces}
                selectedWorkspace={selectedWorkspace}
                onSelect={onSelectWorkspace}
              />
            </div>

            <ul className="mt-1.5 space-y-0.5">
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
                      <Icon aria-hidden="true" size={17} strokeWidth={1.65} />
                      <span>{item.label}</span>
                      {item.view === 'documents' && documentCount !== null ? (
                        <span
                          aria-hidden="true"
                          className="ml-auto font-mono text-[0.6875rem] text-ink-faint"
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
                  <FileUp aria-hidden="true" size={17} strokeWidth={1.65} />
                  <span>Upload</span>
                </a>
              </li>
              {isAdmin ? (
                <li>
                  <button
                    type="button"
                    className="nav-link w-full justify-start"
                    onClick={onCreateWorkspace}
                  >
                    <Plus aria-hidden="true" size={17} strokeWidth={1.65} />
                    <span>New workspace</span>
                  </button>
                </li>
              ) : null}
            </ul>
          </div>
        )}

        <div className={adminMode ? undefined : 'mt-4 border-t border-line pt-3'}>
          <p className="px-2.5 text-xs font-medium text-ink-faint">Platform</p>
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
                  <KeyRound aria-hidden="true" size={17} strokeWidth={1.65} />
                  <span>API keys</span>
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
                  <Users aria-hidden="true" size={17} strokeWidth={1.65} />
                  <span>Users</span>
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
                  <Sparkles aria-hidden="true" size={17} strokeWidth={1.65} />
                  <span>Agent model</span>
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
                <HelpCircle aria-hidden="true" size={17} strokeWidth={1.65} />
                <span>Help</span>
              </button>
            </li>
          </ul>
        </div>

        {/* Integrated desktop chat history (eliminates inner double-sidebar) */}
        {isDesktop && !adminMode && hasMembership && conversation !== undefined ? (
          <div className="mt-4 border-t border-line pt-3">
            <p className="px-2.5 text-xs font-medium text-ink-faint">Your chats</p>
            {orderedSessions.length === 0 ? (
              <p className="px-2.5 pt-2 text-xs leading-5 text-ink-faint">
                Conversations you start are saved in this browser.
              </p>
            ) : (
              <ul aria-label="Chat sessions" className="mt-1.5 space-y-0.5">
                {orderedSessions.map((session) => {
                  const active = chatActive && session.id === conversation.activeId
                  return (
                    <li key={session.id} className="chat-history-entry">
                      <button
                        type="button"
                        className="chat-history-item"
                        aria-current={active ? 'page' : undefined}
                        onClick={() => onSelectSession(session.id)}
                      >
                        <span className="chat-history-item-title">{session.title}</span>
                      </button>
                      <button
                        type="button"
                        className="chat-history-delete"
                        aria-label={`Delete conversation: ${session.title}`}
                        onClick={(event) => {
                          event.stopPropagation()
                          conversation.deleteSession(session.id)
                        }}
                      >
                        <Trash2 aria-hidden="true" size={13} strokeWidth={1.65} />
                      </button>
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        ) : null}

        {adminMode ? (
          <div className="mt-4 border-t border-line pt-3">
            <div className="flex items-center justify-between px-2.5">
              <p className="text-xs font-medium text-ink-faint">Workspaces</p>
              <span className="font-mono text-[0.6875rem] text-ink-faint">{workspaces.length}</span>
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
              <LayoutGrid aria-hidden="true" size={17} strokeWidth={1.65} />
              <span>All workspaces</span>
            </button>
            <button
              type="button"
              className="nav-link mt-0.5 w-full justify-start"
              onClick={onCreateWorkspace}
            >
              <Plus aria-hidden="true" size={17} strokeWidth={1.65} />
              <span>New workspace</span>
            </button>
          </div>
        ) : null}
      </nav>

      {/* Account, theme, and sign-out footer */}
      <div className="border-t border-line p-2.5">
        <div className="flex items-center gap-2.5 rounded-lg px-1.5 py-1">
          <Avatar name={user.username} seed={user.id} size="sm" />
          <div className="min-w-0">
            <p className="truncate text-[0.8125rem] font-medium text-ink">{user.username}</p>
            <p className="text-[0.6875rem] capitalize text-ink-faint">{user.role}</p>
          </div>
          <div className="ml-auto flex items-center gap-0.5">
            <ThemeMenu
              preference={themePreference}
              resolved={themeResolved}
              onSelect={onThemeChange}
            />
            <button
              type="button"
              className="btn-icon"
              aria-label="Sign out"
              onClick={onRequestSignOut}
            >
              <LogOut aria-hidden="true" size={16} strokeWidth={1.65} />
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
        className="flex w-full items-center gap-2.5 rounded-lg border border-transparent bg-transparent px-2.5 py-2 text-left transition-colors hover:bg-[var(--color-nav-hover)] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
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
          <span className="block truncate text-[0.875rem] font-medium text-ink">
            {selectedWorkspace?.name ?? 'No workspace'}
          </span>
          <span className="block text-[0.6875rem] capitalize text-ink-faint">
            {selectedWorkspace?.membership_role ?? 'Not assigned'}
          </span>
        </span>
        {canOpen ? (
          <ChevronDown
            aria-hidden="true"
            strokeWidth={1.65}
            className={`shrink-0 transition-transform duration-150 ${
              open ? 'rotate-180 text-ink' : 'text-ink-faint'
            }`}
            size={15}
          />
        ) : null}
      </button>

      {open && canOpen ? (
        <div
          role="menu"
          aria-label="Switch workspace"
          className="popover-enter absolute inset-x-0 top-[calc(100%+4px)] z-40 overflow-hidden rounded-card border border-line bg-surface p-1 shadow-raised"
        >
          {workspaces.map((workspace) => {
            const active = workspace.id === selectedWorkspace?.id
            return (
              <button
                key={workspace.id}
                type="button"
                role="menuitemradio"
                aria-checked={active}
                className={`flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-sm transition-colors hover:bg-[var(--color-nav-hover)] ${
                  active ? 'font-medium text-ink' : 'text-ink-muted'
                }`}
                aria-label={`Switch to ${workspace.name}`}
                onClick={() => {
                  setOpen(false)
                  onSelect(workspace.id)
                }}
              >
                <Avatar name={workspace.name} seed={workspace.id} size="xs" />
                <span className="min-w-0 flex-1 truncate">{workspace.name}</span>
                <span className="shrink-0 text-[0.6875rem] capitalize text-ink-faint">
                  {workspace.membership_role}
                </span>
                {active ? <Check aria-hidden="true" size={14} strokeWidth={1.75} /> : null}
              </button>
            )
          })}
        </div>
      ) : null}
    </div>
  )
}
