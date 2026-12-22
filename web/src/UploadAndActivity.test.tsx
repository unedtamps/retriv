import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import App from './App'
import { readSessionToken, writeSessionToken } from './session'
import {
  admin,
  owner,
  workspace,
  gotoOverview,
  json,
  installApi,
  makeDocument,
  signIn,
} from './test/appTestHarness'

describe('upload and processing activity', () => {
  it('opens a workspace-contextual upload drawer from the overview', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    const fetchMock = installApi(owner)
    const user = userEvent.setup()

    render(<App />)

    await gotoOverview(user)
    await user.click(screen.getByRole('button', { name: 'Upload document' }))

    const drawer = await screen.findByRole('dialog', { name: 'Upload document' })
    expect(within(drawer).queryByRole('combobox', { name: 'Workspace' })).not.toBeInTheDocument()

    const file = new File(['a representative PDF'], 'drawer-context.pdf', { type: 'application/pdf' })
    await user.upload(within(drawer).getByLabelText('Document'), file)
    await user.click(within(drawer).getByRole('button', { name: 'Upload document' }))

    expect(await within(drawer).findByRole('heading', { name: 'Document accepted' })).toBeInTheDocument()
    expect(fetchMock.mock.calls.filter(([input]) => String(input) === '/v1/workspaces/workspace-1/documents')).toHaveLength(1)
  })

  it('stays on the upload page and follows the picked workspace', async () => {
    window.history.replaceState(null, '', '/upload-context')
    writeSessionToken('member-token')
    installApi(owner, [
      workspace,
      {
        ...workspace,
        id: 'workspace-2',
        name: 'Second space',
        membership_role: 'editor',
      },
    ])
    const user = userEvent.setup()
    render(<App />)

    expect(await screen.findByRole('heading', { name: 'Upload context', level: 1 })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(
      screen.getByRole('button', { name: 'Current workspace Launch notes, switch workspace' }),
    )
    await user.click(screen.getByRole('menuitemradio', { name: 'Switch to Second space' }))
    expect(screen.getByRole('heading', { name: 'Upload context', level: 1 })).toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: 'Workspace' })).toHaveValue('workspace-2')
    expect(window.location.pathname).toBe('/upload-context')
  })

  it('keeps a direct upload route through login and sends multipart only to an uploadable workspace', async () => {
    window.history.replaceState(null, '', '/upload-context')
    const fetchMock = installApi(owner, [
      workspace,
      { ...workspace, id: 'workspace-2', name: 'Read only', membership_role: 'viewer', can_upload: false },
      { ...workspace, id: 'workspace-3', name: 'Catalog only', membership_role: null, can_upload: false },
    ])
    const user = userEvent.setup()

    render(<App />)
    expect(window.location.pathname).toBe('/upload-context')
    await signIn(user)

    expect(await screen.findByRole('heading', { name: 'Upload context', level: 1 })).toBeInTheDocument()
    const select = screen.getByRole('combobox', { name: 'Workspace' })
    expect(within(select).getByRole('option', { name: /Launch notes/ })).toBeInTheDocument()
    expect(within(select).queryByRole('option', { name: /Read only|Catalog only/ })).not.toBeInTheDocument()
    await user.selectOptions(select, workspace.id)
    const file = new File(['a representative PDF'], 'context.pdf', { type: 'application/pdf' })
    await user.upload(screen.getByLabelText('Document'), file)
    expect(screen.getByRole('button', { name: 'Upload document' })).toBeEnabled()
    await user.click(screen.getByRole('button', { name: 'Upload document' }))

    expect(fetchMock.mock.calls.filter(([input]) => String(input) === '/v1/workspaces/workspace-1/documents')).toHaveLength(1)

    expect(await screen.findByRole('heading', { name: 'Document accepted' })).toBeInTheDocument()
    expect(screen.getByText(/context\.pdf · Launch notes · ID/)).toBeInTheDocument()
    expect(window.location.pathname).toBe('/upload-context')
    const uploadCall = fetchMock.mock.calls.find(([input]) => String(input) === '/v1/workspaces/workspace-1/documents')
    if (uploadCall === undefined) throw new Error('Expected an upload request')
    const headers = uploadCall[1]?.headers
    if (!(headers instanceof Headers)) throw new Error('Expected request headers')
    expect(headers.get('Authorization')).toBe('Bearer signed-token')
    expect(headers.get('Content-Type')).toBeNull()
    const body = uploadCall[1]?.body
    if (!(body instanceof FormData)) throw new Error('Expected multipart form data')
    expect((body.get('file') as File).name).toBe('context.pdf')
  })

  it('accepts a CSV for upload, which is stored as rows rather than indexed', async () => {
    const user = userEvent.setup()
    const fetchMock = installApi(owner, [workspace])

    window.history.pushState({}, '', '/upload-context')
    render(<App />)
    await signIn(user)
    expect(await screen.findByRole('heading', { name: 'Upload context', level: 1 })).toBeInTheDocument()
    await user.selectOptions(screen.getByRole('combobox', { name: 'Workspace' }), workspace.id)

    const file = new File(['id,amount\n1,10\n'], 'sales.csv', { type: 'text/csv' })
    await user.upload(screen.getByLabelText('Document'), file)
    expect(screen.getByRole('button', { name: 'Upload document' })).toBeEnabled()
    await user.click(screen.getByRole('button', { name: 'Upload document' }))

    expect(await screen.findByRole('heading', { name: 'Document accepted' })).toBeInTheDocument()
    const uploadCall = fetchMock.mock.calls.find(([input]) => String(input) === '/v1/workspaces/workspace-1/documents')
    if (uploadCall === undefined) throw new Error('Expected an upload request')
    const body = uploadCall[1]?.body
    if (!(body instanceof FormData)) throw new Error('Expected multipart form data')
    expect((body.get('file') as File).name).toBe('sales.csv')
  })

  it('accepts a retriv-json payload for upload, which is stored as declared tables', async () => {
    const user = userEvent.setup()
    const fetchMock = installApi(owner, [workspace])

    window.history.pushState({}, '', '/upload-context')
    render(<App />)
    await signIn(user)
    expect(await screen.findByRole('heading', { name: 'Upload context', level: 1 })).toBeInTheDocument()
    await user.selectOptions(screen.getByRole('combobox', { name: 'Workspace' }), workspace.id)

    const payload = {
      protocol: 'retriv-json',
      version: 1,
      tables: [
        {
          name: 'orders',
          columns: [{ name: 'id', type: 'integer' }],
          records: [{ id: 1 }],
        },
      ],
    }
    const file = new File([JSON.stringify(payload)], 'orders.json', { type: 'application/json' })
    await user.upload(screen.getByLabelText('Document'), file)
    expect(screen.getByRole('button', { name: 'Upload document' })).toBeEnabled()
    await user.click(screen.getByRole('button', { name: 'Upload document' }))

    expect(await screen.findByRole('heading', { name: 'Document accepted' })).toBeInTheDocument()
    const uploadCall = fetchMock.mock.calls.find(([input]) => String(input) === '/v1/workspaces/workspace-1/documents')
    if (uploadCall === undefined) throw new Error('Expected an upload request')
    const body = uploadCall[1]?.body
    if (!(body instanceof FormData)) throw new Error('Expected multipart form data')
    expect((body.get('file') as File).name).toBe('orders.json')
  })

  it('accepts a workbook, which is stored as one table per sheet', async () => {
    const user = userEvent.setup()
    const fetchMock = installApi(owner, [workspace])

    window.history.pushState({}, '', '/upload-context')
    render(<App />)
    await signIn(user)
    expect(await screen.findByRole('heading', { name: 'Upload context', level: 1 })).toBeInTheDocument()
    await user.selectOptions(screen.getByRole('combobox', { name: 'Workspace' }), workspace.id)

    const file = new File(['x'], 'budget.xlsx', {
      type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    })
    await user.upload(screen.getByLabelText('Document'), file)
    expect(screen.getByRole('button', { name: 'Upload document' })).toBeEnabled()
    await user.click(screen.getByRole('button', { name: 'Upload document' }))

    expect(await screen.findByRole('heading', { name: 'Document accepted' })).toBeInTheDocument()
    const uploadCall = fetchMock.mock.calls.find(([input]) => String(input) === '/v1/workspaces/workspace-1/documents')
    if (uploadCall === undefined) throw new Error('Expected an upload request')
    const body = uploadCall[1]?.body
    if (!(body instanceof FormData)) throw new Error('Expected multipart form data')
    expect((body.get('file') as File).name).toBe('budget.xlsx')
  })

  it('accepts a presentation, which is rendered before it is read', async () => {
    const user = userEvent.setup()
    installApi(owner, [workspace])

    window.history.pushState({}, '', '/upload-context')
    render(<App />)
    await signIn(user)
    expect(await screen.findByRole('heading', { name: 'Upload context', level: 1 })).toBeInTheDocument()
    await user.selectOptions(screen.getByRole('combobox', { name: 'Workspace' }), workspace.id)

    const file = new File(['x'], 'deck.pptx', {
      type: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    })
    await user.upload(screen.getByLabelText('Document'), file)
    expect(screen.getByRole('button', { name: 'Upload document' })).toBeEnabled()
  })

  it('rejects a legacy binary spreadsheet the pipeline cannot read', async () => {
    const user = userEvent.setup()
    installApi(owner, [workspace])

    window.history.pushState({}, '', '/upload-context')
    render(<App />)
    await signIn(user)
    expect(await screen.findByRole('heading', { name: 'Upload context', level: 1 })).toBeInTheDocument()
    await user.selectOptions(screen.getByRole('combobox', { name: 'Workspace' }), workspace.id)

    fireEvent.change(screen.getByLabelText('Document'), {
      target: { files: [new File(['x'], 'budget.xls', { type: 'application/vnd.ms-excel' })] },
    })

    expect(await screen.findByRole('alert')).toHaveTextContent('Only PDF, DOCX, PPTX, XLSX, CSV and JSON')
    expect(screen.getByRole('button', { name: 'Upload document' })).toBeDisabled()
  })

  it('shows how many rows a CSV holds, and says plainly how a CSV is used', async () => {
    window.history.replaceState(null, '', '/dashboard?view=documents')
    writeSessionToken('member-token')
    const base = makeDocument({
      size_bytes: 10,
      created_by_user_id: admin.id,
      created_at: '2026-01-01T00:00:00Z',
    })
    installApi(owner, [workspace], undefined, {}, {
      list: {
        items: [
          { ...base, id: 'doc-1', original_filename: 'sales.csv', detected_media_type: 'text/csv', row_count: 900 },
          { ...base, id: 'doc-2', original_filename: 'UNDP.pdf', detected_media_type: 'application/pdf', row_count: 0 },
        ],
        total: 2,
        offset: 0,
        limit: 50,
      },
    })

    render(<App />)

    expect(await screen.findByText('sales.csv')).toBeInTheDocument()
    expect(screen.getByText(/900 rows/)).toBeInTheDocument()
    expect(screen.getByText('UNDP.pdf')).toBeInTheDocument()
    expect(screen.getAllByText(/\b900 rows\b/)).toHaveLength(1)
    expect(screen.queryByText(/\b0 rows\b/)).not.toBeInTheDocument()
  })

  it('keeps the upload constraint to a single short line', async () => {
    installApi(owner, [workspace])
    const user = userEvent.setup()
    window.history.pushState({}, '', '/upload-context')
    render(<App />)
    await signIn(user)

    expect(
      await screen.findByRole('heading', { name: 'Upload context', level: 1 })
    ).toBeInTheDocument()
    expect(screen.getByText('PDF, DOCX, PPTX, XLSX, CSV or JSON.')).toBeInTheDocument()
    expect(screen.queryByText(/queried with SQL/)).not.toBeInTheDocument()
    expect(screen.queryByText(/each sheet as its own table/)).not.toBeInTheDocument()
    expect(screen.queryByText('What happens next')).not.toBeInTheDocument()
  })

  it('navigates to the upload route from the dashboard and follows browser history', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    installApi(owner)
    const user = userEvent.setup()
    render(<App />)

    expect(await gotoOverview(user)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Open navigation' }))
    await user.click(screen.getByRole('link', { name: 'Upload context' }))
    expect(window.location.pathname).toBe('/upload-context')
    expect(screen.getByRole('heading', { name: 'Upload context', level: 1 })).toBeInTheDocument()
    window.history.replaceState(null, '', '/dashboard')
    window.dispatchEvent(new PopStateEvent('popstate'))
    expect(await screen.findByRole('heading', { name: 'Launch notes', level: 1 })).toBeInTheDocument()
  })

  it('shows no upload form when the signed-in user has no eligible workspace', async () => {
    window.history.replaceState(null, '', '/upload-context')
    writeSessionToken('admin-token')
    installApi(admin, [{ ...workspace, membership_role: null, can_upload: false }])
    render(<App />)

    expect(await screen.findByRole('heading', { name: 'No workspaces available for upload' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Upload document' })).not.toBeInTheDocument()
  })

  it('shows duplicate-upload and validation responses without claiming indexing is finished', async () => {
    window.history.replaceState(null, '', '/upload-context')
    writeSessionToken('member-token')
    const duplicate = json(
      makeDocument({
        id: 'existing-document',
        original_filename: 'stored.pdf',
        size_bytes: 8,
        sha256: 'b'.repeat(64),
        created_by_user_id: owner.id,
        duplicate: true,
      }),
    )
    installApi(owner, [workspace], duplicate)
    const user = userEvent.setup()
    render(<App />)
    await screen.findByRole('heading', { name: 'Upload context', level: 1 })
    await user.selectOptions(screen.getByRole('combobox', { name: 'Workspace' }), workspace.id)
    await user.upload(screen.getByLabelText('Document'), new File(['pdf'], 'stored.pdf', { type: 'application/pdf' }))
    await user.click(screen.getByRole('button', { name: 'Upload document' }))
    expect(await screen.findByRole('heading', { name: 'Document already exists' })).toBeInTheDocument()

    installApi(owner, [workspace], json({ detail: 'The file is invalid.', code: 'invalid_document' }, 422))
    await user.upload(screen.getByLabelText('Document'), new File(['invalid'], 'bad.pdf', { type: 'application/pdf' }))
    await user.click(screen.getByRole('button', { name: 'Upload document' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('The file is invalid.')
  })

  it('clears a session rejected by the upload endpoint', async () => {
    window.history.replaceState(null, '', '/upload-context')
    writeSessionToken('expired-token')
    installApi(owner, [workspace], json({ detail: 'Invalid or expired token' }, 401))
    const user = userEvent.setup()
    render(<App />)

    await screen.findByRole('heading', { name: 'Upload context', level: 1 })
    await user.selectOptions(screen.getByRole('combobox', { name: 'Workspace' }), workspace.id)
    await user.upload(screen.getByLabelText('Document'), new File(['pdf'], 'context.pdf', { type: 'application/pdf' }))
    await user.click(screen.getByRole('button', { name: 'Upload document' }))
    expect(await screen.findByRole('button', { name: 'Continue' })).toBeInTheDocument()
    expect(readSessionToken()).toBeNull()
    expect(window.location.pathname).toBe('/upload-context')
  })

  it('keeps the notifications bell in the header without a pipeline status pill', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    installApi(owner)
    const user = userEvent.setup()

    render(<App />)

    await gotoOverview(user)
    expect(screen.queryByRole('button', { name: 'Pipeline status' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Open processing notifications' })).toBeInTheDocument()
  })

  it('shows the in-flight processes in the notifications popover', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    const activeRun = {
      id: 'run-active',
      workspace_id: workspace.id,
      document_id: 'document-active',
      filename: 'report-processing.pdf',
      job_kind: 'extract',
      status: 'embedding',
      attempts: 1,
      chunk_count: 4,
      embedded_chunk_count: 2,
      created_at: '2026-09-24T08:00:00Z',
      started_at: '2026-09-24T08:00:01Z',
      completed_at: null,
    }
    installApi(owner, [workspace], undefined, {
      runs: { items: [activeRun], total: 1 },
    })
    const user = userEvent.setup()

    render(<App />)

    await gotoOverview(user)
    const notificationButton = await screen.findByRole('button', {
      name: 'Open processing notifications, 1 active run',
    })
    await user.click(notificationButton)

    const panel = screen.getByRole('dialog', { name: 'Processing activity' })
    expect(within(panel).getByText('report-processing.pdf')).toBeInTheDocument()
    expect(within(panel).getByText('2/4 embeddings')).toBeInTheDocument()
    expect(within(panel).getByRole('button', { name: 'Refresh processing activity' })).toBeEnabled()
    expect(
      within(panel).queryByText('No unfinished processes across your workspaces.'),
    ).not.toBeInTheDocument()
  })

  it('loads processing activity from the SSE stream instead of polling', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      window.history.replaceState(null, '', '/dashboard')
      writeSessionToken('member-token')
      const fetchMock = installApi(owner, [workspace])
      const countStream = () =>
        fetchMock.mock.calls.filter(
          ([input]) => String(input) === '/v1/processing-runs/stream',
        ).length
      const countPolling = () =>
        fetchMock.mock.calls.filter(([input]) => String(input) === '/v1/processing-runs').length

      render(<App />)

      await waitFor(() => expect(countStream()).toBe(1))
      expect(countPolling()).toBe(0)

      await act(async () => {
        await vi.advanceTimersByTimeAsync(120_000)
      })

      expect(countStream()).toBe(1)
      expect(countPolling()).toBe(0)
    } finally {
      vi.useRealTimers()
    }
  })

  it('applies server-pushed processing updates to the bell and popover', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    const firstRun = {
      id: 'run-first',
      workspace_id: workspace.id,
      document_id: 'document-first',
      filename: 'first-upload.pdf',
      job_kind: 'extract',
      status: 'embedding',
      attempts: 1,
      chunk_count: 0,
      embedded_chunk_count: 0,
      row_count: 0,
      created_at: '2026-09-24T08:00:00Z',
      started_at: '2026-09-24T08:00:01Z',
      completed_at: null,
    }
    const fetchMock = installApi(owner, [workspace], undefined, {
      runs: { items: [firstRun], total: 1 },
    })
    const user = userEvent.setup()

    render(<App />)

    await user.click(
      await screen.findByRole('button', {
        name: 'Open processing notifications, 1 active run',
      }),
    )
    expect(
      await within(
        screen.getByRole('dialog', { name: 'Processing activity' }),
      ).findByText('first-upload.pdf'),
    ).toBeInTheDocument()

    const processingRequests = () =>
      fetchMock.mock.calls.filter(([input]) => {
        const url = String(input)
        return url === '/v1/processing-runs' || url === '/v1/processing-runs/stream'
      }).length
    const before = processingRequests()

    const secondRun = {
      ...firstRun,
      id: 'run-second',
      document_id: 'document-second',
      filename: 'second-upload.pdf',
    }
    await act(async () => {
      fetchMock.pushProcessingActivity({
        type: 'snapshot',
        items: [firstRun, secondRun],
        total: 2,
      })
    })

    expect(
      await screen.findByRole('button', {
        name: 'Open processing notifications, 2 active runs',
      }),
    ).toBeInTheDocument()
    const dialog = screen.getByRole('dialog', { name: 'Processing activity' })
    expect(within(dialog).getByText('first-upload.pdf')).toBeInTheDocument()
    expect(within(dialog).getByText('second-upload.pdf')).toBeInTheDocument()
    expect(processingRequests()).toBe(before)
  })

  it('reloads processing activity only when Refresh is pressed', async () => {
    window.history.replaceState(null, '', '/dashboard')
    writeSessionToken('member-token')
    const firstRun = {
      id: 'run-first',
      workspace_id: workspace.id,
      document_id: 'document-first',
      filename: 'first-upload.pdf',
      job_kind: 'extract',
      status: 'embedding',
      attempts: 1,
      chunk_count: 0,
      embedded_chunk_count: 0,
      created_at: '2026-09-24T08:00:00Z',
      started_at: '2026-09-24T08:00:01Z',
      completed_at: null,
    }
    const processingResponses = {
      runs: { items: [firstRun], total: 1 },
    }
    const fetchMock = installApi(owner, [workspace], undefined, processingResponses)
    const countReloads = () =>
      fetchMock.mock.calls.filter(([input]) => String(input) === '/v1/processing-runs').length
    const user = userEvent.setup()

    render(<App />)

    await user.click(await screen.findByRole('button', {
      name: 'Open processing notifications, 1 active run',
    }))
    expect((await screen.findAllByText('first-upload.pdf')).length).toBeGreaterThanOrEqual(1)
    expect(countReloads()).toBe(0)

    processingResponses.runs = {
      items: [{
        ...firstRun,
        id: 'run-second',
        document_id: 'document-second',
        filename: 'second-upload.pdf',
      }],
      total: 1,
    }

    await user.click(screen.getByRole('button', { name: 'Refresh processing activity' }))

    const dialog = screen.getByRole('dialog', { name: 'Processing activity' })
    expect(await within(dialog).findByText('second-upload.pdf')).toBeInTheDocument()
    expect(within(dialog).queryByText('first-upload.pdf')).not.toBeInTheDocument()
    expect(countReloads()).toBe(1)
  })
})
