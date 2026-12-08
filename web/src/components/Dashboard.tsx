import { useEffect, useState, type ReactNode } from 'react'
import { CheckCircle2, CircleSlash2, X } from 'lucide-react'
import type {
  AppRoute,
  CurrentUser,
  DashboardView,
  DocumentSearchHit,
  DocumentUpload,
  OneTimeCredential,
  Workspace,
} from '../types'
import { api, getErrorMessage, isUnauthorized } from '../api'
import {
  dashboardHref,
  readDashboardView,
  readDashboardWorkspaceId,
} from '../lib/dashboardLocation'
import type { ThemePreference } from '../hooks/useTheme'
import { useProcessingRuns } from '../hooks/useProcessingRuns'
import { useWorkspaceDocuments } from '../hooks/useWorkspaceDocuments'
import { AdminAgentModel } from './AdminAgentModel'
import { AdminRerank } from './AdminRerank'
import { AdminUserPanel } from './AdminUserPanel'
import { AdminWorkspacesPage } from './AdminWorkspaces'
import { AgentChatPage } from './AgentChatPage'
import type { CitationTarget } from './ChatAnswerCard'
import type { PdfHighlightRegion } from './DocumentPdfPreview'
import { useAgentConversation } from '../hooks/useAgentConversation'
import { ApiKeysPanel } from './ApiKeysPanel'
import { AppShell } from './AppShell'
import { ConfirmDialog, Dialog } from './Dialog'
import { CreateWorkspaceDialog } from './CreateWorkspaceDialog'
import { DocumentViewerDrawer } from './DocumentViewerDrawer'
import { CredentialDialog } from './CredentialDialog'
import { EmptyWorkspace, WorkspaceOverview } from './WorkspaceOverview'
import { HelpView } from './HelpView'
import { UploadContext } from './UploadContext'
import { UploadForm } from './UploadForm'
import { WorkspaceDocumentsPage } from './WorkspaceDocumentsPage'
import { WorkspaceMembersPage } from './WorkspaceMembersPage'

interface DashboardProps {
  route: AppRoute
  onNavigate: (route: AppRoute) => void
  user: CurrentUser
  workspaces: Workspace[]
  onRefreshWorkspaces: () => Promise<void>
  onUnauthorized: () => void
  onLogout: () => void
  themePreference: ThemePreference
  onThemeChange: (preference: ThemePreference) => void
}

interface Notice {
  message: string
  tone: 'success' | 'error'
}

export function Dashboard({
  route,
  onNavigate,
  user,
  workspaces,
  onRefreshWorkspaces,
  onUnauthorized,
  onLogout,
  themePreference,
  onThemeChange,
}: DashboardProps) {
  const isAdmin = user.role === 'admin'
  const adminMode = isAdmin && workspaces.every((workspace) => workspace.membership_role === null)
  const hasMembership = workspaces.some((workspace) => workspace.membership_role !== null)
  const [activeView, setActiveView] = useState<DashboardView>(
    () =>
      readDashboardView(window.location.search, isAdmin, adminMode) ??
      (adminMode ? 'admin-overview' : 'overview'),
  )
  const [selectedWorkspaceId, setSelectedWorkspaceId] = useState<string | null>(() =>
    readDashboardWorkspaceId(window.location.search, workspaces),
  )
  const [searchQuery, setSearchQuery] = useState('')
  const [focusDocumentId, setFocusDocumentId] = useState<string | null>(null)
  const [reindexingId, setReindexingId] = useState<string | null>(null)
  const [reindexTarget, setReindexTarget] = useState<DocumentUpload | null>(null)
  const [viewer, setViewer] = useState<{
    document: DocumentUpload
    workspace: Workspace
    page?: number
    ordinal?: number
    highlights?: PdfHighlightRegion[]
    anchors?: string[]
  } | null>(null)
  const [createWorkspaceOpen, setCreateWorkspaceOpen] = useState(false)
  const [uploadOpen, setUploadOpen] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<DocumentUpload | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [credential, setCredential] = useState<OneTimeCredential | null>(null)
  const [notice, setNotice] = useState<Notice | null>(null)

  const preferredWorkspace =
    workspaces.find((workspace) => workspace.membership_role !== null) ?? workspaces[0] ?? null
  const selectedWorkspace =
    workspaces.find((workspace) => workspace.id === selectedWorkspaceId) ??
    preferredWorkspace
  const documents = useWorkspaceDocuments(selectedWorkspace, onUnauthorized)
  const runs = useProcessingRuns(onUnauthorized)
  const conversation = useAgentConversation(onUnauthorized, user.id)

  useEffect(() => {
    if (route !== '/dashboard') return
    const target = dashboardHref(
      activeView,
      adminMode ? null : selectedWorkspaceId,
      adminMode,
    )
    if (`${window.location.pathname}${window.location.search}` !== target) {
      window.history.replaceState(null, '', target)
    }
  }, [route, activeView, selectedWorkspaceId, adminMode])

  function showNotice(message: string, tone: 'success' | 'error' = 'success') {
    setNotice({ message, tone })
  }

  async function openCitation(target: CitationTarget) {
    const workspace =
      workspaces.find((entry) => entry.id === target.workspaceId) ??
      selectedWorkspace
    if (workspace === null) {
      showNotice('The cited document is not in a workspace you can open.', 'error')
      return
    }
    if (!workspace.can_download) {
      showNotice('You do not have permission to open documents in this workspace.', 'error')
      return
    }
    const show = (document: DocumentUpload) => {
      setViewer({
        document,
        workspace,
        page: target.page,
        ordinal: target.ordinal,
      })
      if (target.ordinal === undefined) return
      void api
        .getChunkRegions(workspace.id, document.id, target.ordinal)
        .then(({ regions }) => {
          const highlights = regions.flatMap((region) => {
            const bbox = region.bbox
            if (region.page_no === null || bbox === null) return []
            if (
              region.page_no < 1 ||
              bbox[2] <= bbox[0] ||
              bbox[3] <= bbox[1]
            ) {
              return []
            }
            return [
              {
                page: region.page_no,
                x: bbox[0],
                y: bbox[1],
                width: bbox[2] - bbox[0],
                height: bbox[3] - bbox[1],
              },
            ]
          })
          const anchors = regions
            .map((region) => region.anchor)
            .filter((anchor) => anchor !== '')
          setViewer((current) =>
            current !== null &&
            current.document.id === document.id &&
            current.workspace.id === workspace.id &&
            current.ordinal === target.ordinal
              ? {
                  ...current,
                  page: current.page ?? highlights[0]?.page,
                  highlights,
                  anchors,
                }
              : current,
          )
        })
        .catch((caught: unknown) => {
          if (isUnauthorized(caught)) onUnauthorized()
          // A chunk from an older run has no regions; the page still opens.
        })
    }
    const loaded = documents.data?.items.find(
      (document) =>
        document.id === target.documentId && document.workspace_id === workspace.id,
    )
    if (loaded !== undefined) {
      show(loaded)
      return
    }
    try {
      const document = await api.getDocument(workspace.id, target.documentId)
      show(document)
    } catch (caught) {
      if (isUnauthorized(caught)) {
        onUnauthorized()
        return
      }
      showNotice(
        getErrorMessage(caught) ||
          'The cited document is no longer available in this workspace.',
        'error',
      )
    }
  }

  function selectView(view: DashboardView) {
    if (route !== '/dashboard') onNavigate('/dashboard')
    setActiveView(view)
  }

  function selectWorkspace(workspaceId: string) {
    setSelectedWorkspaceId(workspaceId)
    setSearchQuery('')
  }

  function openDocument(hit: DocumentSearchHit) {
    if (route !== '/dashboard') onNavigate('/dashboard')
    setSelectedWorkspaceId(hit.workspace_id)
    setActiveView('documents')
    setSearchQuery(hit.filename)
    setFocusDocumentId(hit.document_id)
    window.setTimeout(() => setFocusDocumentId(null), 2200)
  }

  async function openDocumentById(documentId: string, workspaceOverride?: Workspace) {
    const workspace = workspaceOverride ?? selectedWorkspace
    if (workspace === null || !workspace.can_download) return
    const loaded = documents.data?.items.find(
      (item) => item.id === documentId && item.workspace_id === workspace.id,
    )
    if (loaded !== undefined) {
      setViewer({ document: loaded, workspace })
      return
    }
    try {
      const fetched = await api.getDocument(workspace.id, documentId)
      setViewer({ document: fetched, workspace })
    } catch (caught) {
      if (isUnauthorized(caught)) onUnauthorized()
      else showNotice(getErrorMessage(caught), 'error')
    }
  }

  function openUpload() {
    if (selectedWorkspace === null || !selectedWorkspace.can_upload) return
    setUploadOpen(true)
  }

  async function deleteDocument() {
    if (deleteTarget === null || selectedWorkspace === null) return
    setDeleting(true)
    try {
      await api.deleteDocument(selectedWorkspace.id, deleteTarget.id)
      documents.setData((current) =>
        current === null
          ? current
          : {
              ...current,
              items: current.items.filter((item) => item.id !== deleteTarget.id),
              total: Math.max(0, current.total - 1),
            },
      )
      showNotice(`${deleteTarget.original_filename} deleted from ${selectedWorkspace.name}.`)
      setDeleteTarget(null)
    } catch (caught) {
      if (isUnauthorized(caught)) onUnauthorized()
      else showNotice(getErrorMessage(caught), 'error')
    } finally {
      setDeleting(false)
    }
  }

  async function reindexDocument() {
    if (reindexTarget === null || selectedWorkspace === null) return
    setReindexingId(reindexTarget.id)
    try {
      const updated = await api.reindexDocument(selectedWorkspace.id, reindexTarget.id)
      documents.setData((current) =>
        current === null
          ? current
          : {
              ...current,
              items: current.items.map((item) => (item.id === updated.id ? updated : item)),
            },
      )
      showNotice(`${updated.original_filename} queued for reindexing.`)
      setReindexTarget(null)
      runs.reload()
    } catch (caught) {
      if (isUnauthorized(caught)) onUnauthorized()
      else showNotice(getErrorMessage(caught), 'error')
    } finally {
      setReindexingId(null)
    }
  }

  return (
    <AppShell
      route={route}
      activeView={activeView}
      onNavigate={onNavigate}
      onSelectView={selectView}
      onSelectWorkspace={selectWorkspace}
      onCreateWorkspace={() => setCreateWorkspaceOpen(true)}
      adminMode={adminMode}
      user={user}
      workspaces={workspaces}
      runs={runs}
      conversation={conversation}
      documentCount={adminMode || selectedWorkspace === null ? null : documents.data?.total ?? null}
      selectedWorkspace={selectedWorkspace}
      searchQuery={searchQuery}
      onSearchQueryChange={setSearchQuery}
      onOpenDocument={openDocument}
      onUnauthorized={onUnauthorized}
      onLogout={onLogout}
      themePreference={themePreference}
      onThemeChange={onThemeChange}
    >
      {route === '/upload-context' ? (
        <UploadContext
          workspaces={workspaces}
          selectedWorkspaceId={selectedWorkspaceId}
          onUnauthorized={onUnauthorized}
        />
      ) : activeView === 'api-keys' ? (
        <PlatformPage
          eyebrow="Programmatic access"
          title="API keys"
          description="Keys authenticate MCP clients with your identity. Workspace access is checked on every call, so membership changes apply immediately."
        >
          <ApiKeysPanel onUnauthorized={onUnauthorized} onNotice={showNotice} />
        </PlatformPage>
      ) : activeView === 'users' && isAdmin ? (
        <PlatformPage
          eyebrow="Platform administration"
          title="Users"
          description="Create accounts, reset passwords and keep the platform directory current."
        >
          <AdminUserPanel
            currentUserId={user.id}
            onCredential={setCredential}
            onUnauthorized={onUnauthorized}
            onNotice={showNotice}
          />
        </PlatformPage>
      ) : activeView === 'agent-model' && isAdmin ? (
        <PlatformPage
          eyebrow="Platform administration"
          title="Agent harness"
          description="The one chat model every workspace agent answers with, plus the optional retrieval reranker. Both connection tests prove the endpoints before anyone uses them."
        >
          <div className="grid gap-4">
            <AdminAgentModel onUnauthorized={onUnauthorized} onNotice={showNotice} />
            <AdminRerank onUnauthorized={onUnauthorized} onNotice={showNotice} />
          </div>
        </PlatformPage>
      ) : activeView === 'help' ? (
        <PlatformPage
          eyebrow="Workspace reference"
          title="Help"
          description="The roles, the document states, and every code the interface will show you."
        >
          <HelpView />
        </PlatformPage>
      ) : adminMode ? (
        <AdminWorkspacesPage
          onUnauthorized={onUnauthorized}
          onNotice={showNotice}
        />
      ) : selectedWorkspace === null ? (
        <EmptyWorkspace onCreate={isAdmin ? () => setCreateWorkspaceOpen(true) : undefined} />
      ) : activeView === 'chat' && !adminMode && hasMembership ? (
        <AgentChatPage
          conversation={conversation}
          runs={runs}
          workspace={selectedWorkspace}
          workspaceCount={workspaces.filter((entry) => entry.membership_role !== null).length}
          onOpenSource={(target) => void openCitation(target)}
        />
      ) : activeView === 'documents' ? (
        <WorkspaceDocumentsPage
          workspace={selectedWorkspace}
          documents={documents}
          runs={runs}
          focusDocumentId={focusDocumentId}
          canReindex={selectedWorkspace.membership_role === 'owner'}
          reindexingId={reindexingId}
          onReindex={setReindexTarget}
          canView={selectedWorkspace.can_download}
          onView={(document) => {
            if (selectedWorkspace !== null) {
              setViewer({ document, workspace: selectedWorkspace })
            }
          }}
          onOpenDocumentById={(documentId) => void openDocumentById(documentId)}
          onUnauthorized={onUnauthorized}
          onNotice={showNotice}
          onUpload={openUpload}
          onDeleteDocument={setDeleteTarget}
        />
      ) : activeView === 'members' ? (
        <WorkspaceMembersPage
          workspace={selectedWorkspace}
          isAdmin={isAdmin}
          onChanged={onRefreshWorkspaces}
          onUnauthorized={onUnauthorized}
          onNotice={showNotice}
        />
      ) : (
        <WorkspaceOverview
          workspace={selectedWorkspace}
          documents={documents}
          onUpload={openUpload}
          onOpenMembers={() => setActiveView('members')}
          onOpenChat={() => setActiveView('chat')}
          onOpenDocument={(documentId) => {
            setFocusDocumentId(documentId)
            setActiveView('documents')
          }}
          onResumeConversation={(conversationId) => {
            conversation.selectSession(conversationId)
            setActiveView('chat')
          }}
          onUnauthorized={onUnauthorized}
        />
      )}

      {createWorkspaceOpen ? (
        <CreateWorkspaceDialog
          open
          onUnauthorized={onUnauthorized}
          onClose={() => setCreateWorkspaceOpen(false)}
          onCreated={async (workspace) => {
            setCreateWorkspaceOpen(false)
            showNotice(`${workspace.name} created with its initial owner.`)
            await onRefreshWorkspaces()
            setSelectedWorkspaceId(workspace.id)
            setActiveView('overview')
          }}
        />
      ) : null}

      {uploadOpen && selectedWorkspace !== null ? (
        <Dialog
          open
          variant="drawer"
          drawerWidth="narrow"
          title="Upload document"
          eyebrow={`${selectedWorkspace.name} · ${selectedWorkspace.slug}`}
          description="Add a file to this workspace. Extraction and indexing continue in the background."
          onClose={() => setUploadOpen(false)}
        >
          <div className="drawer-scroll px-5 py-5 sm:px-6">
            <UploadForm
              workspaces={workspaces}
              initialWorkspaceId={selectedWorkspace.id}
              lockWorkspace
              onUnauthorized={onUnauthorized}
              onUploaded={() => {
                documents.reload()
                showNotice('Document accepted. Indexing continues in the background.')
              }}
            />
          </div>
        </Dialog>
      ) : null}

      <ConfirmDialog
        open={reindexTarget !== null}
        title="Reindex this document?"
        description={`${reindexTarget?.original_filename ?? 'This document'} will be extracted again with the current pipeline. Its existing chunks, tables and image descriptions are replaced once the new run finishes, and it stays unavailable for search while that happens.`}
        confirmLabel="Reindex document"
        busy={reindexingId !== null}
        onClose={() => setReindexTarget(null)}
        onConfirm={reindexDocument}
      />

      <ConfirmDialog
        open={deleteTarget !== null}
        title="Delete this document?"
        description={`${deleteTarget?.original_filename ?? 'This document'} and its indexed context will be permanently removed from ${selectedWorkspace?.name ?? 'this workspace'}. This cannot be undone.`}
        confirmLabel="Delete document"
        busy={deleting}
        destructive
        onClose={() => setDeleteTarget(null)}
        onConfirm={deleteDocument}
      />

      {viewer === null ? null : (
        <DocumentViewerDrawer
          document={viewer.document}
          workspace={viewer.workspace}
          page={viewer.page}
          highlights={viewer.highlights}
          anchors={viewer.anchors}
          onOpenDocument={(documentId) => void openDocumentById(documentId, viewer.workspace)}
          onUnauthorized={onUnauthorized}
          onClose={() => setViewer(null)}
        />
      )}

      <CredentialDialog credential={credential} onClose={() => setCredential(null)} />

      {notice === null ? null : (
        <div
          className={notice.tone === 'error' ? 'toast toast-error' : 'toast'}
          role="status"
          aria-live="polite"
        >
          {notice.tone === 'error' ? (
            <CircleSlash2 aria-hidden="true" size={17} />
          ) : (
            <CheckCircle2 aria-hidden="true" size={17} />
          )}
          <span>{notice.message}</span>
          <button
            type="button"
            className="btn btn-quiet ml-auto"
            aria-label="Dismiss notification"
            onClick={() => setNotice(null)}
          >
            <X aria-hidden="true" size={15} />
          </button>
        </div>
      )}
    </AppShell>
  )
}

function PlatformPage({
  eyebrow,
  title,
  description,
  children,
}: {
  eyebrow: string
  title: string
  description: string
  children: ReactNode
}) {
  return (
    <div className="mx-auto max-w-6xl px-4 py-6 sm:px-6 lg:px-8 lg:py-8">
      <header className="border-b border-line pb-5">
        <p className="eyebrow">{eyebrow}</p>
        <h1 className="mt-1.5 text-xl font-semibold tracking-[-0.02em] text-ink">{title}</h1>
        <p className="mt-1.5 max-w-2xl text-sm leading-6 text-ink-muted">{description}</p>
      </header>
      <div className="mt-5">{children}</div>
    </div>
  )
}
