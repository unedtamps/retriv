import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { ChatAnswerCard, stripDuplicateVisualTables } from './ChatAnswerCard'
import { VisualCard } from './VisualCard'
import type { AgentVisualSpec } from '../types'

const BAR_VISUAL: AgentVisualSpec = {
  id: 'vis-1',
  kind: 'bar',
  title: 'Quarterly Revenue',
  subtitle: 'FY24 vs FY25',
  unit: 'USD M',
  labels: ['Q1', 'Q2', 'Q3'],
  series: [
    { name: 'FY24', values: [120, 145, 160] },
    { name: 'FY25', values: [135, 165, 185] },
  ],
  citations: [1],
  footnote: 'Unaudited quarterly figures',
}

const TABLE_VISUAL: AgentVisualSpec = {
  id: 'vis-2',
  kind: 'table',
  title: 'Regional Breakdown',
  unit: 'USD',
  columns: [
    { label: 'Region', align: 'left' },
    { label: 'Revenue', align: 'right', format: 'currency' },
  ],
  rows: [
    ['APAC', 420],
    ['EMEA', 380],
    ['North America', 610],
    ['LATAM', 125],
    ['MEA', 95],
    ['ANZ', 210],
  ],
}

const KPI_VISUAL: AgentVisualSpec = {
  id: 'vis-3',
  kind: 'kpi',
  title: 'FY25 Snapshot',
  metrics: [
    { label: 'Revenue', value: '$391B', delta: '+8.2%', tone: 'positive', note: 'YoY' },
    { label: 'Operating Margin', value: '31.4%', delta: '+0.9pp', tone: 'positive' },
  ],
}

describe('VisualCard', () => {
  it('renders a bar chart, toggles series visibility, switches to data table, and fires citation click', () => {
    const onCitationClick = vi.fn()
    render(<VisualCard visual={BAR_VISUAL} onCitationClick={onCitationClick} />)

    expect(screen.getByText('Quarterly Revenue')).toBeInTheDocument()
    expect(screen.getByText('USD M')).toBeInTheDocument()
    expect(screen.getByRole('img', { name: 'Quarterly Revenue' })).toBeInTheDocument()

    const fy24Legend = screen.getByRole('button', { name: 'FY24' })
    expect(fy24Legend).toHaveAttribute('aria-pressed', 'true')
    fireEvent.click(fy24Legend)
    expect(fy24Legend).toHaveAttribute('aria-pressed', 'false')

    const svg = screen.getByRole('img', { name: 'Quarterly Revenue' })
    const firstBar = svg.querySelector('rect.cursor-pointer')
    expect(firstBar).not.toBeNull()
    fireEvent.mouseEnter(firstBar!)
    const tooltip = screen.getByRole('tooltip')
    expect(tooltip).toHaveTextContent('Q1')
    expect(tooltip).toHaveTextContent('FY25')
    expect(tooltip).toHaveTextContent('135')
    fireEvent.mouseLeave(svg.parentElement!)
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Data' }))
    expect(screen.getByRole('table')).toBeInTheDocument()
    expect(screen.getByText('165')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '[1]' }))
    expect(onCitationClick).toHaveBeenCalledWith(1)
  })

  it('filters and sorts rows in a rich interactive table', () => {
    render(<VisualCard visual={TABLE_VISUAL} />)

    const search = screen.getByLabelText('Filter table rows')
    fireEvent.change(search, { target: { value: 'EMEA' } })
    expect(screen.getByText('EMEA')).toBeInTheDocument()
    expect(screen.queryByText('APAC')).not.toBeInTheDocument()

    fireEvent.change(search, { target: { value: '' } })
    fireEvent.click(screen.getByRole('button', { name: 'Revenue' }))
    const rows = screen.getAllByRole('row')
    expect(rows[1]).toHaveTextContent('MEA')
  })

  it('renders KPI metric cards with deltas', () => {
    render(<VisualCard visual={KPI_VISUAL} />)
    expect(screen.getByText('FY25 Snapshot')).toBeInTheDocument()
    expect(screen.getByText('$391B')).toBeInTheDocument()
    expect(screen.getByText('+8.2%')).toBeInTheDocument()
  })

  it('renders visuals inside ChatAnswerCard and opens cited page directly on marker click', async () => {
    const onOpenSource = vi.fn()
    render(
      <ChatAnswerCard
        calls={[]}
        texts={['Revenue grew steadily across all quarters [1].']}
        sources={[
          {
            index: 1,
            document_id: '00000000-0000-0000-0000-000000000001',
            workspace_id: 'ws-1',
            filename: 'q4.pdf',
            ordinal: 4,
            page_numbers: [7],
          },
        ]}
        visuals={[BAR_VISUAL]}
        streaming={false}
        busy={false}
        errors={[]}
        onOpenSource={onOpenSource}
      />,
    )
    expect(screen.getByRole('img', { name: 'Quarterly Revenue' })).toBeInTheDocument()

    const proseMarker = await screen.findByRole('link', { name: '[1]' })
    fireEvent.click(proseMarker)
    expect(onOpenSource).toHaveBeenCalledWith({
      documentId: '00000000-0000-0000-0000-000000000001',
      workspaceId: 'ws-1',
      filename: 'q4.pdf',
      page: 7,
      ordinal: 4,
    })
    expect(screen.getByRole('button', { name: /1 source/ })).toHaveAttribute(
      'aria-expanded',
      'true',
    )

    onOpenSource.mockClear()
    fireEvent.click(screen.getByRole('button', { name: '[1]' }))
    expect(onOpenSource).toHaveBeenCalledWith({
      documentId: '00000000-0000-0000-0000-000000000001',
      workspaceId: 'ws-1',
      filename: 'q4.pdf',
      page: 7,
      ordinal: 4,
    })
  })

  it('strips a duplicate Markdown table when a matching table visual is already shown', () => {
    const visitingTable: AgentVisualSpec = {
      id: 'vis-1',
      kind: 'table',
      title: 'Jam Melawat',
      columns: [{ label: 'Bangsal / Unit' }, { label: 'Jam Melawat' }],
      rows: [
        ['General Wards (bangsal umum)', '12.00pm - 2.00pm'],
        ['Intensive Care Unit (ICU)', '12.00pm - 2.00pm'],
      ],
      citations: [1],
    }

    const duplicated = [
      'Berikut jam melawat menurut panduan [1]:',
      '',
      '| Bangsal / Unit | Jam Melawat |',
      '| --- | --- |',
      '| General Wards (bangsal umum) | 12.00pm - 2.00pm |',
      '| Intensive Care Unit (ICU) | 12.00pm - 2.00pm |',
      '',
      'Catatan tambahan dari dokumen [1].',
    ].join('\n')

    const cleaned = stripDuplicateVisualTables(duplicated, [visitingTable])
    expect(cleaned).toBe(
      'Berikut jam melawat menurut panduan [1]:\n\nCatatan tambahan dari dokumen [1].',
    )

    const unrelatedTable = [
      'Ringkasan kontak:',
      '',
      '| Departemen | Ekstensi |',
      '| --- | --- |',
      '| Farmasi | 101 |',
      '| Radiologi | 202 |',
    ].join('\n')
    expect(stripDuplicateVisualTables(unrelatedTable, [visitingTable])).toBe(unrelatedTable)
  })
})
