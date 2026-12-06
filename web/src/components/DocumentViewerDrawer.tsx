import { lazy, Suspense, useEffect, useState } from 'react'
import { AlertTriangle, Download, ExternalLink, LoaderCircle, Maximize2, Minimize2 } from 'lucide-react'
import { api, getErrorMessage, isUnauthorized } from '../api'
import { cachedDocument, loadDocument, type DocumentFile } from '../lib/documentCache'
import type { DocumentUpload, Workspace } from '../types'
import { Dialog } from './Dialog'
import { DocumentDocxPreview } from './DocumentDocxPreview'
import { DocumentJsonPreview } from './DocumentJsonPreview'
import { DocumentSheetPreview } from './DocumentSheetPreview'
import type { PdfHighlightRegion } from './DocumentPdfPreview'

const DocumentPdfPreview = lazy(() =>
  import('./DocumentPdfPreview').then((module) => ({
    default: module.DocumentPdfPreview,
  })),
)

interface DocumentViewerDrawerProps {
  document: DocumentUpload
  workspace: Workspace
  onUnauthorized: () => void
  onClose: () => void
  onOpenDocument?: (documentId: string) => void
  /** The PDF page a citation points at; ignored by the other previews. */
  page?: number
  /** Provenance regions to draw over the PDF page. */
  highlights?: PdfHighlightRegion[]
  /** DOCX block anchors to scroll to and highlight. */
  anchors?: string[]
}

const DOCX_MEDIA_TYPE =
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
const XLSX_MEDIA_TYPE =
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'

export function DocumentViewerDrawer({
  document,
  workspace,
  onUnauthorized,
  onClose,
  onOpenDocument,
  page,
  highlights,
  anchors,
}: DocumentViewerDrawerProps) {
  const [loaded, setLoaded] = useState<DocumentFile | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [expanded, setExpanded] = useState(false)
  const [reloadTick, setReloadTick] = useState(0)
  const cached = cachedDocument(document)
  const file = loaded ?? cached
  const isPdf = document.detected_media_type === 'application/pdf'
  const isDocx = document.detected_media_type === DOCX_MEDIA_TYPE
  const isJson = document.detected_media_type === 'application/json'
  const isSheet =
    document.detected_media_type === 'text/csv' ||
    document.detected_media_type === XLSX_MEDIA_TYPE

  useEffect(() => {
    if (cachedDocument(document) !== null) return
    // Deliberately not abortable. The fetch is owned by the cache and shared
    // between callers, so aborting it on effect cleanup (which StrictMode runs
    // immediately after mount) would leave a dead promise in the in-flight map
    // and the viewer stuck on "Loading" forever. A mounted flag is enough to
    // ignore a result that arrives after the drawer closed.
    let mounted = true
    loadDocument(document, () => api.fetchDocumentBlob(workspace.id, document.id))
      .then((next) => {
        if (mounted) setLoaded(next)
      })
      .catch((caught: unknown) => {
        if (!mounted) return
        if (isUnauthorized(caught)) onUnauthorized()
        else setError(getErrorMessage(caught))
      })
    return () => {
      mounted = false
    }
  }, [document, workspace.id, onUnauthorized, reloadTick])

  const ready = file !== null

  return (
    <Dialog
      open
      variant="wide"
      fullScreen={expanded}
      eyebrow={workspace.name}
      title={document.original_filename}
      onClose={onClose}
      headerActions={
        <>
          <button
            type="button"
            className="btn-icon"
            aria-label={
              expanded
                ? `Restore ${document.original_filename} to a window`
                : `Expand ${document.original_filename} to full screen`
            }
            aria-pressed={expanded}
            onClick={() => setExpanded((current) => !current)}
          >
            {expanded ? (
              <Minimize2 aria-hidden="true" size={17} />
            ) : (
              <Maximize2 aria-hidden="true" size={17} />
            )}
          </button>
          <a
            className="btn-icon aria-disabled:pointer-events-none aria-disabled:opacity-45"
            href={file?.url ?? '#'}
            download={document.original_filename}
            aria-label={`Download ${document.original_filename}`}
            aria-disabled={!ready}
            onClick={(event) => {
              if (!ready) event.preventDefault()
            }}
          >
            <Download aria-hidden="true" size={17} />
          </a>
          <a
            className="btn-icon aria-disabled:pointer-events-none aria-disabled:opacity-45"
            href={file?.url ?? '#'}
            target="_blank"
            rel="noreferrer"
            aria-label={`Open ${document.original_filename} in a new tab`}
            aria-disabled={!ready}
            onClick={(event) => {
              if (!ready) event.preventDefault()
            }}
          >
            <ExternalLink aria-hidden="true" size={17} />
          </a>
        </>
      }
    >
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-paper">
        {document.version?.is_superseded ? (
          <div
            role="note"
            className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-warn-soft/60 px-4 py-2 text-xs text-ink"
          >
            <div className="flex min-w-0 items-center gap-2">
              <AlertTriangle aria-hidden="true" size={14} className="shrink-0 text-warn" />
              <span className="truncate">
                <strong className="font-semibold">Superseded revision</strong> (v
                {document.version.version_rank}/{document.version.version_count})
                {document.version.latest_filename ? (
                  <>
                    {' · '}Newer version:{' '}
                    <span className="font-medium">{document.version.latest_filename}</span>
                  </>
                ) : null}
              </span>
            </div>
            {document.version.latest_document_id && onOpenDocument !== undefined ? (
              <button
                type="button"
                className="btn btn-secondary h-7 shrink-0 px-2.5 text-xs"
                onClick={() => {
                  const latestId = document.version?.latest_document_id
                  if (latestId) onOpenDocument(latestId)
                }}
              >
                Open latest
              </button>
            ) : null}
          </div>
        ) : null}
        <div className="min-h-0 flex-1 overflow-hidden">
          {error !== null ? (
            <div className="error-note m-4 items-center justify-between" role="alert">
              <span>{error}</span>
              <button
                type="button"
                className="btn btn-secondary btn-sm shrink-0"
                onClick={() => {
                  setError(null)
                  setReloadTick((tick) => tick + 1)
                }}
              >
                Retry
              </button>
            </div>
          ) : isDocx ? (
            <DocumentDocxPreview
              document={document}
              workspace={workspace}
              anchors={anchors}
              onUnauthorized={onUnauthorized}
            />
          ) : isJson ? (
            <DocumentJsonPreview
              document={document}
              workspace={workspace}
              onUnauthorized={onUnauthorized}
            />
          ) : isSheet ? (
            <DocumentSheetPreview
              document={document}
              workspace={workspace}
              onUnauthorized={onUnauthorized}
            />
          ) : file === null ? (
            <div
              className="flex h-full items-center justify-center gap-2 text-sm text-ink-muted"
              role="status"
            >
              <LoaderCircle aria-hidden="true" className="animate-spin" size={17} />
              Loading preview…
            </div>
          ) : isPdf ? (
            <Suspense
              fallback={
                <div
                  className="flex h-full items-center justify-center gap-2 text-sm text-ink-muted"
                  role="status"
                >
                  <LoaderCircle aria-hidden="true" className="animate-spin" size={17} />
                  Loading the PDF viewer…
                </div>
              }
            >
              <DocumentPdfPreview
                key={`${workspace.id}:${document.id}`}
                document={document}
                workspace={workspace}
                page={page}
                highlights={highlights}
                onUnauthorized={onUnauthorized}
              />
            </Suspense>
          ) : (
            <div className="flex h-full flex-col items-center justify-center gap-2 px-6 text-center">
              <p className="text-sm font-medium text-ink">No inline preview for this file type</p>
              <p className="max-w-sm text-sm leading-6 text-ink-muted">
                {document.detected_media_type} cannot be rendered in the browser. Download it to open
                it locally.
              </p>
            </div>
          )}
        </div>
      </div>
    </Dialog>
  )
}
