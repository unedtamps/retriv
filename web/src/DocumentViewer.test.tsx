import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import App from './App'
import { writeSessionToken } from './session'

vi.mock('./lib/pdf', () => ({
  loadPdf: vi.fn(async () => ({
    pdf: { numPages: 3 },
    destroy: vi.fn(async () => undefined),
  })),
  renderPdfPage: vi.fn(() => ({
    promise: Promise.resolve({ width: 600, height: 800 }),
    cancel: vi.fn(),
  })),
  renderPdfTextLayer: vi.fn(() => ({
    promise: Promise.resolve(),
    cancel: vi.fn(),
  })),
}))
import { buildDocx, DOCX_MEDIA_TYPE } from './test/docxFixture'
import { owner, workspace, installApi, makeDocument } from './test/appTestHarness'

describe('document viewer', () => {
  it('opens a document in the viewer and reuses the cached bytes', async () => {
    window.history.replaceState(null, '', '/dashboard?view=documents')
    writeSessionToken('member-token')
    const document = makeDocument()
    const fetchMock = installApi(owner, [workspace], undefined, {}, {
      list: { items: [document], total: 1, offset: 0, limit: 50 },
    })
    const user = userEvent.setup()

    render(<App />)

    expect(await screen.findByText('launch-review.pdf')).toBeInTheDocument()

    const downloadCalls = () =>
      fetchMock.mock.calls.filter(([input]) => String(input).includes('/download')).length

    await user.click(screen.getByRole('button', { name: 'View launch-review.pdf' }))
    const viewer = await screen.findByRole('dialog', { name: 'launch-review.pdf' })
    await waitFor(() => expect(downloadCalls()).toBe(1))

    await user.click(within(viewer).getByRole('button', { name: 'Close launch-review.pdf' }))
    expect(screen.queryByRole('dialog', { name: 'launch-review.pdf' })).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'View launch-review.pdf' }))
    expect(await screen.findByRole('dialog', { name: 'launch-review.pdf' })).toBeInTheDocument()
    await waitFor(() => expect(downloadCalls()).toBe(1))
  })

  it('shows the error instead of a blank viewer when the download is refused', async () => {
    window.history.replaceState(null, '', '/dashboard?view=documents')
    writeSessionToken('member-token')
    installApi(owner, [workspace], undefined, {}, {
      list: {
        items: [makeDocument({ sha256: 'b'.repeat(64) })],
        total: 1,
        offset: 0,
        limit: 50,
      },
      download: 'forbidden',
    })
    const user = userEvent.setup()

    render(<App />)

    expect(await screen.findByText('launch-review.pdf')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'View launch-review.pdf' }))

    const viewer = await screen.findByRole('dialog', { name: 'launch-review.pdf' })
    expect(await within(viewer).findByRole('alert')).toBeInTheDocument()
    expect(within(viewer).queryByTitle('launch-review.pdf')).not.toBeInTheDocument()
  })

  it('lays out a Word document instead of refusing to preview it', async () => {
    window.history.replaceState(null, '', '/dashboard?view=documents')
    writeSessionToken('member-token')
    const docx = await buildDocx('Business Case Answer Sheet')
    installApi(owner, [workspace], undefined, {}, {
      list: {
        items: [
          makeDocument({
            id: 'document-docx',
            original_filename: 'business-case.docx',
            detected_media_type: DOCX_MEDIA_TYPE,
            size_bytes: docx.size,
            sha256: 'c'.repeat(64),
          }),
        ],
        total: 1,
        offset: 0,
        limit: 50,
      },
      downloadBlob: docx,
    })
    const user = userEvent.setup()

    render(<App />)

    expect(await screen.findByText('business-case.docx')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'View business-case.docx' }))

    const viewer = await screen.findByRole('dialog', { name: 'business-case.docx' })
    const preview = await within(viewer).findByTestId('docx-preview', {}, { timeout: 5000 })
    expect(within(viewer).queryByText('No inline preview for this file type')).not.toBeInTheDocument()

    await waitFor(() =>
      expect(preview.shadowRoot?.textContent).toContain('Business Case Answer Sheet'),
    )
  })

  it('renders a retriv-json document as its declared table', async () => {
    window.history.replaceState(null, '', '/dashboard?view=documents')
    writeSessionToken('member-token')
    const payload = {
      protocol: 'retriv-json',
      version: 1,
      tables: [
        {
          name: 'orders',
          columns: [
            { name: 'id', type: 'integer', nullable: false },
            { name: 'total', type: 'number' },
          ],
          records: [
            { id: 1001, total: 42.5 },
            { id: 1002, total: 17 },
          ],
        },
      ],
    }
    const blob = new Blob([JSON.stringify(payload)], { type: 'application/json' })
    installApi(owner, [workspace], undefined, {}, {
      list: {
        items: [
          makeDocument({
            id: 'document-json-1',
            original_filename: 'orders.json',
            detected_media_type: 'application/json',
            size_bytes: blob.size,
            sha256: 'e'.repeat(64),
          }),
        ],
        total: 1,
        offset: 0,
        limit: 50,
      },
      downloadBlob: blob,
    })
    const user = userEvent.setup()

    render(<App />)

    expect(await screen.findByText('orders.json')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'View orders.json' }))

    const viewer = await screen.findByRole('dialog', { name: 'orders.json' })
    expect(await within(viewer).findByText('orders')).toBeInTheDocument()
    expect(within(viewer).getByText('1001')).toBeInTheDocument()
    expect(within(viewer).getByRole('button', { name: 'Raw' })).toBeInTheDocument()
    expect(within(viewer).queryByText('No inline preview for this file type')).not.toBeInTheDocument()
  })

  it('fetches a Word document once across repeated previews', async () => {
    window.history.replaceState(null, '', '/dashboard?view=documents')
    writeSessionToken('member-token')
    const docx = await buildDocx('Repeat preview')
    const fetchMock = installApi(owner, [workspace], undefined, {}, {
      list: {
        items: [
          makeDocument({
            id: 'document-docx-2',
            original_filename: 'repeat.docx',
            detected_media_type: DOCX_MEDIA_TYPE,
            size_bytes: docx.size,
            sha256: 'd'.repeat(64),
          }),
        ],
        total: 1,
        offset: 0,
        limit: 50,
      },
      downloadBlob: docx,
    })
    const user = userEvent.setup()

    const downloadCalls = () =>
      fetchMock.mock.calls.filter(([input]) => String(input).includes('/download')).length

    render(<App />)

    expect(await screen.findByText('repeat.docx')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'View repeat.docx' }))
    const first = await screen.findByRole('dialog', { name: 'repeat.docx' })
    await within(first).findByTestId('docx-preview', {}, { timeout: 5000 })
    await waitFor(() => expect(downloadCalls()).toBe(1))

    await user.click(within(first).getByRole('button', { name: 'Close repeat.docx' }))
    await user.click(screen.getByRole('button', { name: 'View repeat.docx' }))

    const second = await screen.findByRole('dialog', { name: 'repeat.docx' })
    await within(second).findByTestId('docx-preview')
    expect(downloadCalls()).toBe(1)
  })
})
