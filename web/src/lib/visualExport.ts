import type { AgentVisualSpec, TableCell, TableColumn } from '../types'

export const PALETTE = [
  '#0285ff',
  '#0d9488',
  '#5d5d5d',
  '#059669',
  '#d97706',
  '#3b9eff',
  '#e11d48',
  '#0284c7',
  '#737373',
  '#14b8a6',
  '#b45309',
  '#262626',
]

export function seriesColor(index: number, explicit?: string): string {
  return explicit || PALETTE[index % PALETTE.length]
}

export function formatNumber(value: number, unit?: string): string {
  const abs = Math.abs(value)
  let formatted: string
  if (abs >= 1_000_000_000) {
    formatted = `${(value / 1_000_000_000).toFixed(2).replace(/\.?0+$/, '')}B`
  } else if (abs >= 1_000_000) {
    formatted = `${(value / 1_000_000).toFixed(2).replace(/\.?0+$/, '')}M`
  } else if (abs >= 10_000) {
    formatted = Math.round(value).toLocaleString()
  } else if (Number.isInteger(value)) {
    formatted = value.toLocaleString()
  } else {
    formatted = Number(value.toFixed(2)).toLocaleString()
  }
  return unit === '%' ? `${formatted}%` : formatted
}

export function formatCell(cell: TableCell, format?: TableColumn['format'], unit?: string): string {
  if (cell === null || cell === undefined) return '—'
  if (typeof cell === 'boolean') return cell ? 'Yes' : 'No'
  if (typeof cell === 'number') {
    if (format === 'percent') return `${Number(cell.toFixed(2)).toLocaleString()}%`
    if (format === 'currency') {
      const prefix = unit && unit !== '%' ? `${unit} ` : ''
      return `${prefix}${cell.toLocaleString(undefined, { maximumFractionDigits: 2 })}`
    }
    return cell.toLocaleString(undefined, { maximumFractionDigits: 2 })
  }
  return String(cell)
}

export function niceTicks(minVal: number, maxVal: number, target = 5): {
  min: number
  max: number
  ticks: number[]
} {
  let lo = minVal
  let hi = maxVal
  if (lo === hi) {
    if (lo === 0) return { min: 0, max: 1, ticks: [0, 0.25, 0.5, 0.75, 1] }
    const pad = Math.abs(lo) * 0.2
    lo -= pad
    hi += pad
  }
  const span = hi - lo
  const rawStep = span / Math.max(target - 1, 1)
  const exp = rawStep > 0 ? Math.floor(Math.log10(Math.abs(rawStep))) : 0
  const frac = rawStep > 0 ? rawStep / 10 ** exp : 1
  const niceFrac = frac <= 1 ? 1 : frac <= 2 ? 2 : frac <= 2.5 ? 2.5 : frac <= 5 ? 5 : 10
  const step = niceFrac * 10 ** exp
  const niceMin = Math.floor(lo / step) * step
  const niceMax = Math.ceil(hi / step) * step
  const ticks: number[] = []
  for (let cur = niceMin, guard = 0; cur <= niceMax + step * 1e-6 && guard < 20; cur += step, guard += 1) {
    ticks.push(Math.abs(cur) < step * 1e-9 ? 0 : Number(cur.toFixed(10)))
  }
  return { min: niceMin, max: niceMax, ticks }
}

export function truncate(text: string, max: number): string {
  return text.length <= max ? text : `${text.slice(0, Math.max(1, max - 1))}…`
}

export function safeFilename(title: string, ext: string): string {
  const slug = title
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 48)
  return `${slug || 'retriv-visual'}.${ext}`
}

export function tabularDataOf(visual: AgentVisualSpec): { columns: TableColumn[]; rows: TableCell[][] } {
  if (visual.kind === 'table') {
    return { columns: visual.columns ?? [], rows: visual.rows ?? [] }
  }
  if (visual.kind === 'kpi') {
    return {
      columns: [
        { label: 'Metric', align: 'left' },
        { label: 'Value', align: 'right' },
        { label: 'Change', align: 'right' },
        { label: 'Note', align: 'left' },
      ],
      rows: (visual.metrics ?? []).map((m) => [m.label, m.value, m.delta ?? null, m.note ?? null]),
    }
  }
  if (visual.kind === 'scatter') {
    return {
      columns: [
        { label: 'Series', align: 'left' },
        { label: 'Label', align: 'left' },
        { label: visual.x_label ?? 'X', align: 'right', format: 'number' },
        { label: visual.y_label ?? 'Y', align: 'right', format: 'number' },
      ],
      rows: (visual.scatter_series ?? []).flatMap((s) =>
        s.points.map((pt) => [s.name, pt.label ?? null, pt.x, pt.y]),
      ),
    }
  }
  const series = visual.series ?? []
  const labels = visual.labels ?? []
  return {
    columns: [
      { label: visual.x_label ?? 'Category', align: 'left' },
      ...series.map((s) => ({ label: s.name, align: 'right' as const, format: 'number' as const })),
    ],
    rows: labels.map((label, i) => [label, ...series.map((s) => s.values[i] ?? null)]),
  }
}

export function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function exportCsv(visual: AgentVisualSpec): void {
  const { columns, rows } = tabularDataOf(visual)
  const csvCell = (val: TableCell): string => {
    const text = val === null || val === undefined ? '' : String(val)
    return /[",\n\r]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text
  }
  const lines = [
    columns.map((c) => csvCell(c.label)).join(','),
    ...rows.map((row) => row.map(csvCell).join(',')),
  ]
  downloadBlob(
    new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8' }),
    safeFilename(visual.title, 'csv'),
  )
}

export async function exportXlsx(visual: AgentVisualSpec): Promise<void> {
  const XLSX = await import('xlsx')
  const { columns, rows } = tabularDataOf(visual)
  const aoa = [columns.map((c) => c.label), ...rows.map((row) => row.map((v) => v ?? ''))]
  const sheet = XLSX.utils.aoa_to_sheet(aoa)
  const wb = XLSX.utils.book_new()
  XLSX.utils.book_append_sheet(wb, sheet, 'Data')
  const buf = XLSX.write(wb, { bookType: 'xlsx', type: 'array' })
  downloadBlob(
    new Blob([buf], {
      type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    }),
    safeFilename(visual.title, 'xlsx'),
  )
}

export function exportSvgAsPng(svgEl: SVGSVGElement, title: string): void {
  const clone = svgEl.cloneNode(true) as SVGSVGElement
  const vb = svgEl.viewBox.baseVal
  const w = vb && vb.width > 0 ? vb.width : svgEl.clientWidth || 720
  const h = vb && vb.height > 0 ? vb.height : svgEl.clientHeight || 360
  clone.setAttribute('width', String(w))
  clone.setAttribute('height', String(h))
  const computed = window.getComputedStyle(document.documentElement)
  const bg = computed.getPropertyValue('--color-chat-surface').trim() || '#fffdfa'
  const ink = computed.getPropertyValue('--color-chat-ink').trim() || '#18222d'
  const muted = computed.getPropertyValue('--color-chat-muted').trim() || '#5e6872'
  const grid = computed.getPropertyValue('--color-chat-line').trim() || '#d9d5cc'
  const xml = new XMLSerializer()
    .serializeToString(clone)
    .replaceAll('var(--color-chat-surface)', bg)
    .replaceAll('var(--color-chat-ink)', ink)
    .replaceAll('var(--color-chat-muted)', muted)
    .replaceAll('var(--color-chat-line)', grid)
  const svgBlob = new Blob([xml], { type: 'image/svg+xml;charset=utf-8' })
  const url = URL.createObjectURL(svgBlob)
  const img = new Image()
  img.onload = () => {
    const scale = 2
    const canvas = document.createElement('canvas')
    canvas.width = w * scale
    canvas.height = h * scale
    const ctx = canvas.getContext('2d')
    if (ctx !== null) {
      ctx.fillStyle = bg
      ctx.fillRect(0, 0, canvas.width, canvas.height)
      ctx.scale(scale, scale)
      ctx.drawImage(img, 0, 0, w, h)
      canvas.toBlob((pngBlob) => {
        if (pngBlob !== null) downloadBlob(pngBlob, safeFilename(title, 'png'))
      }, 'image/png')
    }
    URL.revokeObjectURL(url)
  }
  img.onerror = () => URL.revokeObjectURL(url)
  img.src = url
}
