import { ArrowRight, LockKeyhole } from 'lucide-react'
import type { Workspace } from '../types'
import { UploadForm } from './UploadForm'
import { Panel, PanelHeader } from './ui/Panel'

interface UploadContextProps {
  workspaces: Workspace[]
  selectedWorkspaceId?: string | null
  onUnauthorized: () => void
}

export function UploadContext({
  workspaces,
  selectedWorkspaceId,
  onUnauthorized,
}: UploadContextProps) {
  const availableWorkspaces = workspaces.filter((workspace) => workspace.can_upload)
  const followsSidebar =
    selectedWorkspaceId !== null &&
    selectedWorkspaceId !== undefined &&
    availableWorkspaces.some((workspace) => workspace.id === selectedWorkspaceId)

  return (
    <div className="mx-auto max-w-5xl px-4 py-8 sm:px-6 lg:px-8">
      <header className="border-b border-line pb-6">
        <p className="eyebrow">Document intake</p>
        <h1 className="mt-2 text-xl font-semibold tracking-[-0.02em] text-ink">Upload context</h1>
      </header>

      {availableWorkspaces.length === 0 ? (
        <Panel className="mt-6">
          <div className="px-6 py-12 text-center">
            <LockKeyhole className="mx-auto text-ink-faint" aria-hidden="true" size={28} />
            <h2 className="mt-4 text-lg font-semibold text-ink">
              No workspaces available for upload
            </h2>
            <p className="mx-auto mt-2 max-w-lg text-sm leading-6 text-ink-muted">
              Ask a workspace owner for editor access. A platform admin role alone is not enough.
            </p>
            <a href="/dashboard" className="btn btn-secondary mt-6">
              View workspaces
              <ArrowRight aria-hidden="true" size={16} />
            </a>
          </div>
        </Panel>
      ) : (
        <Panel className="mt-6">
          <PanelHeader eyebrow="New document" title="Destination and file" />
          <div className="px-5 py-6">
            <UploadForm
              workspaces={workspaces}
              initialWorkspaceId={followsSidebar ? selectedWorkspaceId : undefined}
              onUnauthorized={onUnauthorized}
            />
          </div>
        </Panel>
      )}
    </div>
  )
}
