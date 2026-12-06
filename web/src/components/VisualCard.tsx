import { useMemo, useRef, useState } from 'react'
import { ArrowDown, ArrowUp, BarChart3, Download, Search, Table2 } from 'lucide-react'
import type { AgentVisualSpec, TableCell, TableColumn } from '../types'

const PALETTE = [
  '#446e96',
  '#2f7d6d',
  '#b3402a',
  '#5d5a8c',
  '#8a6e3b',
  '#36788e',
  '#c26d4a',
  '#4e6e58',
  '#7b5b7a',
  '#5a738e',
  '#9c7a44',
  '#637381',
]

function seriesColor(index: number, explicit?: string): string {
  return explicit || PALETTE[index % PALETTE.length]
}

function formatNumber(value: number, unit?: string): string {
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

function formatCell(cell: TableCell, format?: TableColumn['format'], unit?: string): string {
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

function niceTicks(minVal: number, maxVal: number, target = 5): {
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

function truncate(text: string, max: number): string {
  return text.length <= max ? text : `${text.slice(0, Math.max(1, max - 1))}…`
}

function safeFilename(title: string, ext: string): string {
  const slug = title
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 48)
  return `${slug || 'retriv-visual'}.${ext}`
}

function tabularDataOf(visual: AgentVisualSpec): { columns: TableColumn[]; rows: TableCell[][] } {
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

function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

function exportCsv(visual: AgentVisualSpec): void {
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

async function exportXlsx(visual: AgentVisualSpec): Promise<void> {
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

function exportSvgAsPng(svgEl: SVGSVGElement, title: string): void {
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

interface TooltipState {
  heading: string
  lines: Array<{ color?: string; label: string; value: string }>
}

interface PointerPos {
  x: number
  y: number
  stageW: number
  stageH: number
}

function FloatingTooltip({
  tooltip,
  pointer,
}: {
  tooltip: TooltipState | null
  pointer: PointerPos | null
}) {
  if (tooltip === null) return null
  const x = pointer?.x ?? 24
  const y = pointer?.y ?? 24
  const stageW = pointer?.stageW || 640
  const stageH = pointer?.stageH || 300
  const flipLeft = x > stageW * 0.58
  const top = Math.max(8, Math.min(y - 16, Math.max(8, stageH - 120)))
  const style: React.CSSProperties = flipLeft
    ? { right: `${Math.max(8, stageW - x + 14)}px`, top: `${top}px` }
    : { left: `${Math.max(8, x + 14)}px`, top: `${top}px` }

  return (
    <div className="visual-tooltip" style={style} role="tooltip">
      <div className="visual-tooltip-head">{tooltip.heading}</div>
      <div className="visual-tooltip-rows">
        {tooltip.lines.map((line, i) => (
          <div className="visual-tooltip-row" key={i}>
            <span className="visual-tooltip-label">
              {line.color ? <span className="visual-dot" style={{ background: line.color }} /> : null}
              <span>{line.label}</span>
            </span>
            <strong className="font-mono tabular-nums">{line.value}</strong>
          </div>
        ))}
      </div>
    </div>
  )
}

function InteractiveTable({
  columns,
  rows,
  unit,
}: {
  columns: TableColumn[]
  rows: TableCell[][]
  unit?: string
}) {
  const [filter, setFilter] = useState('')
  const [sortCol, setSortCol] = useState<number | null>(null)
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('asc')

  const filteredRows = useMemo(() => {
    const q = filter.trim().toLowerCase()
    const base =
      q === ''
        ? rows
        : rows.filter((row) =>
            row.some((cell) => String(cell ?? '').toLowerCase().includes(q)),
          )
    if (sortCol === null) return base
    return [...base].sort((left, right) => {
      const a = left[sortCol]
      const b = right[sortCol]
      if (a === b) return 0
      if (a === null || a === undefined) return 1
      if (b === null || b === undefined) return -1
      const cmp =
        typeof a === 'number' && typeof b === 'number'
          ? a - b
          : String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: 'base' })
      return sortDir === 'asc' ? cmp : -cmp
    })
  }, [rows, filter, sortCol, sortDir])

  const toggleSort = (colIdx: number) => {
    if (sortCol === colIdx) {
      setSortDir((dir) => (dir === 'asc' ? 'desc' : 'asc'))
    } else {
      setSortCol(colIdx)
      setSortDir('asc')
    }
  }

  return (
    <div className="visual-table-wrap">
      {rows.length > 5 ? (
        <div className="visual-table-toolbar">
          <label className="visual-table-search">
            <Search size={12} aria-hidden="true" />
            <input
              type="search"
              value={filter}
              onChange={(event) => setFilter(event.target.value)}
              placeholder="Filter rows…"
              aria-label="Filter table rows"
            />
          </label>
          <span className="visual-table-count">
            {filteredRows.length === rows.length
              ? `${rows.length} rows`
              : `${filteredRows.length} of ${rows.length} rows`}
          </span>
        </div>
      ) : null}
      <div className="visual-table-scroll">
        <table className="visual-table">
          <thead>
            <tr>
              {columns.map((col, idx) => (
                <th
                  key={`${col.label}-${idx}`}
                  className={col.align === 'right' ? 'text-right' : col.align === 'center' ? 'text-center' : 'text-left'}
                >
                  <button
                    type="button"
                    className="visual-sort-btn"
                    onClick={() => toggleSort(idx)}
                  >
                    <span>{col.label}</span>
                    {sortCol === idx ? (
                      sortDir === 'asc' ? (
                        <ArrowUp size={11} aria-hidden="true" />
                      ) : (
                        <ArrowDown size={11} aria-hidden="true" />
                      )
                    ) : null}
                  </button>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {filteredRows.length === 0 ? (
              <tr>
                <td colSpan={Math.max(1, columns.length)} className="visual-table-empty">
                  No matching rows.
                </td>
              </tr>
            ) : (
              filteredRows.map((row, rIdx) => (
                <tr key={rIdx}>
                  {columns.map((col, cIdx) => {
                    const cell = row[cIdx]
                    const isNum =
                      typeof cell === 'number' ||
                      col.format === 'number' ||
                      col.format === 'currency' ||
                      col.format === 'percent'
                    const alignClass =
                      col.align === 'right' || (col.align === undefined && isNum)
                        ? 'text-right'
                        : col.align === 'center'
                          ? 'text-center'
                          : 'text-left'
                    return (
                      <td
                        key={cIdx}
                        className={`${alignClass}${isNum ? ' font-mono tabular-nums' : ''}`}
                      >
                        {formatCell(cell, col.format, unit)}
                      </td>
                    )
                  })}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function InteractiveSvgChart({
  visual,
  hiddenSeries,
  svgRef,
}: {
  visual: AgentVisualSpec
  hiddenSeries: Set<number>
  svgRef: React.RefObject<SVGSVGElement | null>
}) {
  const stageRef = useRef<HTMLDivElement | null>(null)
  const [tooltip, setTooltip] = useState<TooltipState | null>(null)
  const [pointer, setPointer] = useState<PointerPos | null>(null)
  const [hoveredIdx, setHoveredIdx] = useState<number | null>(null)
  const labels = visual.labels ?? []
  const allSeries = visual.series ?? []
  const visibleSeries = allSeries
    .map((s, originalIndex) => ({ ...s, originalIndex }))
    .filter((s) => !hiddenSeries.has(s.originalIndex))

  const updatePointer = (event: React.MouseEvent) => {
    const stage = stageRef.current
    if (stage === null) return
    const rect = stage.getBoundingClientRect()
    setPointer({
      x: event.clientX - rect.left,
      y: event.clientY - rect.top,
      stageW: rect.width,
      stageH: rect.height,
    })
  }

  const clearHover = () => {
    setTooltip(null)
    setHoveredIdx(null)
  }

  if (visual.kind === 'pie' || visual.kind === 'donut') {
    const rawValues = allSeries[0]?.values ?? []
    const slices = labels
      .map((label, i) => ({ label, value: rawValues[i] ?? 0, color: PALETTE[i % PALETTE.length] }))
      .filter((s) => s.value > 0)
    const total = slices.reduce((sum, s) => sum + s.value, 0) || 1
    const width = 680
    const height = Math.max(250, Math.min(380, 60 + slices.length * 24))
    const cx = 148
    const cy = height / 2
    const r = Math.min(108, height * 0.42)
    const innerR = visual.kind === 'donut' ? r * 0.56 : 0
    let angle = -Math.PI / 2

    return (
      <div
        ref={stageRef}
        className="visual-chart-stage"
        onMouseMove={updatePointer}
        onMouseLeave={clearHover}
      >
        <svg
          ref={svgRef}
          viewBox={`0 0 ${width} ${height}`}
          className="visual-svg"
          role="img"
          aria-label={visual.title}
        >
          {slices.map((slice, idx) => {
            const sweep = (slice.value / total) * Math.PI * 2
            const start = angle
            const end = angle + sweep
            angle = end
            const pct = ((slice.value / total) * 100).toFixed(1)
            const onEnter = (event: React.MouseEvent) => {
              updatePointer(event)
              setHoveredIdx(idx)
              setTooltip({
                heading: slice.label,
                lines: [
                  {
                    color: slice.color,
                    label: allSeries[0]?.name ?? 'Value',
                    value: `${formatNumber(slice.value, visual.unit)} (${pct}%)`,
                  },
                ],
              })
            }
            if (slices.length === 1 || sweep >= Math.PI * 2 - 1e-4) {
              return (
                <g key={idx} onMouseEnter={onEnter} className="cursor-pointer">
                  <circle cx={cx} cy={cy} r={r} fill={slice.color} />
                  {innerR > 0 ? <circle cx={cx} cy={cy} r={innerR} fill="var(--color-chat-surface)" /> : null}
                </g>
              )
            }
            const x1 = cx + r * Math.cos(start)
            const y1 = cy + r * Math.sin(start)
            const x2 = cx + r * Math.cos(end)
            const y2 = cy + r * Math.sin(end)
            const large = sweep > Math.PI ? 1 : 0
            const d =
              innerR > 0
                ? `M ${x1} ${y1} A ${r} ${r} 0 ${large} 1 ${x2} ${y2} L ${cx + innerR * Math.cos(end)} ${cy + innerR * Math.sin(end)} A ${innerR} ${innerR} 0 ${large} 0 ${cx + innerR * Math.cos(start)} ${cy + innerR * Math.sin(start)} Z`
                : `M ${cx} ${cy} L ${x1} ${y1} A ${r} ${r} 0 ${large} 1 ${x2} ${y2} Z`
            return (
              <path
                key={idx}
                d={d}
                fill={slice.color}
                stroke="var(--color-chat-surface)"
                strokeWidth={1.5}
                opacity={hoveredIdx !== null && hoveredIdx !== idx ? 0.65 : 1}
                className="visual-interactive-shape"
                onMouseEnter={onEnter}
              />
            )
          })}
          {visual.kind === 'donut' ? (
            <>
              <text
                x={cx}
                y={cy - 4}
                textAnchor="middle"
                fontSize={11}
                fill="var(--color-chat-muted)"
              >
                Total
              </text>
              <text
                x={cx}
                y={cy + 15}
                textAnchor="middle"
                fontSize={14}
                fontWeight={700}
                fontFamily="var(--font-mono)"
                fill="var(--color-chat-ink)"
              >
                {formatNumber(total, visual.unit)}
              </text>
            </>
          ) : null}
          {slices.slice(0, 12).map((slice, idx) => {
            const ly = Math.max(24, (height - Math.min(slices.length, 12) * 24) / 2) + idx * 24
            const pct = ((slice.value / total) * 100).toFixed(1)
            return (
              <g key={`leg-${idx}`}>
                <rect x={305} y={ly - 9} width={10} height={10} rx={2} fill={slice.color} />
                <text x={322} y={ly} fontSize={12} fill="var(--color-chat-ink)">
                  {truncate(slice.label, 26)}
                </text>
                <text
                  x={width - 68}
                  y={ly}
                  textAnchor="end"
                  fontSize={11.5}
                  fontFamily="var(--font-mono)"
                  fill="var(--color-chat-ink)"
                >
                  {formatNumber(slice.value, visual.unit)}
                </text>
                <text
                  x={width - 14}
                  y={ly}
                  textAnchor="end"
                  fontSize={11}
                  fontFamily="var(--font-mono)"
                  fill="var(--color-chat-muted)"
                >
                  {pct}%
                </text>
              </g>
            )
          })}
        </svg>
        <FloatingTooltip tooltip={tooltip} pointer={pointer} />
      </div>
    )
  }

  if (visual.kind === 'horizontal_bar') {
    const nCats = labels.length
    const nSer = Math.max(1, visibleSeries.length)
    const rowH = Math.max(28, 17 * nSer + 10)
    const width = 680
    const leftPad = Math.max(92, Math.min(190, Math.max(...labels.map((l) => l.length), 8) * 6.8 + 20))
    const rightPad = 68
    const topPad = 14
    const bottomPad = 32
    const plotH = Math.max(110, nCats * rowH)
    const height = topPad + plotH + bottomPad
    const plotW = width - leftPad - rightPad
    const vals = visibleSeries.flatMap((s) => s.values.filter((v): v is number => v !== null))
    const { min, max, ticks } = niceTicks(
      vals.length ? Math.min(0, ...vals) : 0,
      vals.length ? Math.max(0, ...vals) : 1,
      5,
    )
    const span = max - min || 1
    const xPos = (v: number) => leftPad + ((v - min) / span) * plotW
    const zeroX = xPos(0)
    const bandH = plotH / Math.max(1, nCats)
    const usableH = Math.max(6, bandH - 8)
    const gap = nSer > 1 ? 2 : 0
    const barH = Math.min((usableH - gap * (nSer - 1)) / nSer, 22)

    return (
      <div
        ref={stageRef}
        className="visual-chart-stage"
        onMouseMove={updatePointer}
        onMouseLeave={clearHover}
      >
        <svg
          ref={svgRef}
          viewBox={`0 0 ${width} ${height}`}
          className="visual-svg"
          role="img"
          aria-label={visual.title}
        >
          {ticks.map((tick, i) => {
            const tx = xPos(tick)
            return (
              <g key={i}>
                <line
                  x1={tx}
                  y1={topPad}
                  x2={tx}
                  y2={topPad + plotH}
                  stroke="var(--color-chat-line)"
                  strokeOpacity={tick === 0 ? 0.9 : 0.45}
                />
                <text
                  x={tx}
                  y={topPad + plotH + 18}
                  textAnchor="middle"
                  fontSize={10.5}
                  fontFamily="var(--font-mono)"
                  fill="var(--color-chat-muted)"
                >
                  {formatNumber(tick, visual.unit)}
                </text>
              </g>
            )
          })}
          {labels.map((label, catIdx) => {
            const bandTop = topPad + catIdx * bandH
            const cy = bandTop + bandH / 2
            const totalH = barH * nSer + gap * (nSer - 1)
            const startY = cy - totalH / 2
            const isHovered = hoveredIdx === catIdx
            return (
              <g
                key={catIdx}
                onMouseEnter={(event) => {
                  updatePointer(event)
                  setHoveredIdx(catIdx)
                  setTooltip({
                    heading: label,
                    lines: visibleSeries.map((s) => ({
                      color: seriesColor(s.originalIndex, s.color),
                      label: s.name,
                      value:
                        s.values[catIdx] === null || s.values[catIdx] === undefined
                          ? '—'
                          : formatNumber(s.values[catIdx] as number, visual.unit),
                    })),
                  })
                }}
              >
                <rect
                  x={leftPad}
                  y={bandTop}
                  width={plotW}
                  height={bandH}
                  rx={3}
                  fill="var(--color-chat-line)"
                  fillOpacity={isHovered ? 0.22 : 0}
                  className="cursor-pointer"
                />
                <text
                  x={leftPad - 10}
                  y={cy + 4}
                  textAnchor="end"
                  fontSize={11.5}
                  fill="var(--color-chat-ink)"
                >
                  {truncate(label, 24)}
                </text>
                {visibleSeries.map((s, sIdx) => {
                  const val = s.values[catIdx]
                  if (val === null || val === undefined) return null
                  const by = startY + sIdx * (barH + gap)
                  const vx = xPos(val)
                  const left = Math.min(vx, zeroX)
                  const bw = Math.max(1.5, Math.abs(vx - zeroX))
                  const color = seriesColor(s.originalIndex, s.color)
                  return (
                    <g key={s.originalIndex}>
                      <rect
                        x={left}
                        y={by}
                        width={bw}
                        height={barH}
                        rx={2.5}
                        fill={color}
                        className="visual-interactive-shape"
                      />
                      <text
                        x={val >= 0 ? left + bw + 6 : left - 6}
                        y={by + barH / 2 + 3.5}
                        textAnchor={val >= 0 ? 'start' : 'end'}
                        fontSize={10}
                        fontFamily="var(--font-mono)"
                        fill="var(--color-chat-ink)"
                      >
                        {formatNumber(val, visual.unit)}
                      </text>
                    </g>
                  )
                })}
              </g>
            )
          })}
        </svg>
        <FloatingTooltip tooltip={tooltip} pointer={pointer} />
      </div>
    )
  }

  if (visual.kind === 'scatter') {
    const allScatter = visual.scatter_series ?? []
    const visibleScatter = allScatter
      .map((s, originalIndex) => ({ ...s, originalIndex }))
      .filter((s) => !hiddenSeries.has(s.originalIndex))
    const xs = visibleScatter.flatMap((s) => s.points.map((p) => p.x))
    const ys = visibleScatter.flatMap((s) => s.points.map((p) => p.y))
    const width = 680
    const height = 320
    const leftPad = 68
    const rightPad = 24
    const topPad = 18
    const bottomPad = 42
    const plotW = width - leftPad - rightPad
    const plotH = height - topPad - bottomPad
    const xScale = niceTicks(xs.length ? Math.min(...xs) : 0, xs.length ? Math.max(...xs) : 1, 5)
    const yScale = niceTicks(ys.length ? Math.min(...ys) : 0, ys.length ? Math.max(...ys) : 1, 5)
    const xPos = (v: number) => leftPad + ((v - xScale.min) / (xScale.max - xScale.min || 1)) * plotW
    const yPos = (v: number) =>
      topPad + plotH - ((v - yScale.min) / (yScale.max - yScale.min || 1)) * plotH

    return (
      <div
        ref={stageRef}
        className="visual-chart-stage"
        onMouseMove={updatePointer}
        onMouseLeave={clearHover}
      >
        <svg
          ref={svgRef}
          viewBox={`0 0 ${width} ${height}`}
          className="visual-svg"
          role="img"
          aria-label={visual.title}
        >
          {yScale.ticks.map((tick, i) => {
            const ty = yPos(tick)
            return (
              <g key={`y-${i}`}>
                <line
                  x1={leftPad}
                  y1={ty}
                  x2={leftPad + plotW}
                  y2={ty}
                  stroke="var(--color-chat-line)"
                  strokeOpacity={0.5}
                />
                <text
                  x={leftPad - 8}
                  y={ty + 4}
                  textAnchor="end"
                  fontSize={10.5}
                  fontFamily="var(--font-mono)"
                  fill="var(--color-chat-muted)"
                >
                  {formatNumber(tick, visual.unit)}
                </text>
              </g>
            )
          })}
          {xScale.ticks.map((tick, i) => {
            const tx = xPos(tick)
            return (
              <g key={`x-${i}`}>
                <line
                  x1={tx}
                  y1={topPad}
                  x2={tx}
                  y2={topPad + plotH}
                  stroke="var(--color-chat-line)"
                  strokeOpacity={0.4}
                />
                <text
                  x={tx}
                  y={topPad + plotH + 18}
                  textAnchor="middle"
                  fontSize={10.5}
                  fontFamily="var(--font-mono)"
                  fill="var(--color-chat-muted)"
                >
                  {formatNumber(tick)}
                </text>
              </g>
            )
          })}
          {visibleScatter.map((s) => {
            const color = seriesColor(s.originalIndex, s.color)
            return s.points.map((pt, pIdx) => (
              <circle
                key={`${s.originalIndex}-${pIdx}`}
                cx={xPos(pt.x)}
                cy={yPos(pt.y)}
                r={5.5}
                fill={color}
                fillOpacity={0.84}
                stroke="var(--color-chat-surface)"
                strokeWidth={1.2}
                className="visual-interactive-shape"
                onMouseEnter={(event) => {
                  updatePointer(event)
                  setTooltip({
                    heading: pt.label || s.name,
                    lines: [
                      { color, label: visual.x_label ?? 'X', value: formatNumber(pt.x) },
                      { color, label: visual.y_label ?? 'Y', value: formatNumber(pt.y, visual.unit) },
                    ],
                  })
                }}
              />
            ))
          })}
        </svg>
        <FloatingTooltip tooltip={tooltip} pointer={pointer} />
      </div>
    )
  }

  // Vertical bar, stacked_bar, line, area
  const nCats = labels.length
  const nSer = Math.max(1, visibleSeries.length)
  const rotateX = nCats > 7 || labels.some((l) => l.length > 11)
  const width = 680
  const leftPad = 68
  const rightPad = 20
  const topPad = 20
  const bottomPad = rotateX ? 62 : 36
  const height = 300 + (rotateX ? 24 : 0)
  const plotW = width - leftPad - rightPad
  const plotH = height - topPad - bottomPad

  let dataMin = 0
  let dataMax = 1
  if (visual.kind === 'stacked_bar') {
    const totals = labels.map((_, i) =>
      visibleSeries.reduce((sum, s) => sum + (s.values[i] ?? 0), 0),
    )
    dataMin = 0
    dataMax = totals.length ? Math.max(...totals, 1) : 1
  } else {
    const vals = visibleSeries.flatMap((s) => s.values.filter((v): v is number => v !== null))
    if (vals.length > 0) {
      dataMin = visual.kind === 'line' ? Math.min(...vals) : Math.min(0, ...vals)
      dataMax = visual.kind === 'line' ? Math.max(...vals) : Math.max(0, ...vals)
    }
  }
  const { min, max, ticks } = niceTicks(dataMin, dataMax, 5)
  const ySpan = max - min || 1
  const yPos = (v: number) => topPad + plotH - ((v - min) / ySpan) * plotH
  const zeroY = yPos(Math.max(min, Math.min(0, max)))
  const groupW = plotW / Math.max(1, nCats)
  const xLinePos = (i: number) =>
    nCats <= 1 ? leftPad + plotW / 2 : leftPad + (i / (nCats - 1)) * plotW

  const isLineLike = visual.kind === 'line' || visual.kind === 'area'
  const labelStep = isLineLike ? Math.max(1, Math.ceil(nCats / 12)) : 1

  const triggerCategoryHover = (catIdx: number, event: React.MouseEvent) => {
    updatePointer(event)
    setHoveredIdx(catIdx)
    setTooltip({
      heading: labels[catIdx] ?? '',
      lines: visibleSeries.map((s) => ({
        color: seriesColor(s.originalIndex, s.color),
        label: s.name,
        value:
          s.values[catIdx] === null || s.values[catIdx] === undefined
            ? '—'
            : formatNumber(s.values[catIdx] as number, visual.unit),
      })),
    })
  }

  return (
    <div
      ref={stageRef}
      className="visual-chart-stage"
      onMouseMove={updatePointer}
      onMouseLeave={clearHover}
    >
      <svg
        ref={svgRef}
        viewBox={`0 0 ${width} ${height}`}
        className="visual-svg"
        role="img"
        aria-label={visual.title}
      >
        {ticks.map((tick, i) => {
          const ty = yPos(tick)
          return (
            <g key={i}>
              <line
                x1={leftPad}
                y1={ty}
                x2={leftPad + plotW}
                y2={ty}
                stroke="var(--color-chat-line)"
                strokeOpacity={tick === 0 ? 0.9 : 0.45}
              />
              <text
                x={leftPad - 8}
                y={ty + 4}
                textAnchor="end"
                fontSize={10.5}
                fontFamily="var(--font-mono)"
                fill="var(--color-chat-muted)"
              >
                {formatNumber(tick, visual.unit)}
              </text>
            </g>
          )
        })}

        {isLineLike ? (
          <>
            {hoveredIdx !== null ? (
              <line
                x1={xLinePos(hoveredIdx)}
                y1={topPad}
                x2={xLinePos(hoveredIdx)}
                y2={topPad + plotH}
                stroke="var(--color-chat-muted)"
                strokeWidth={1}
                strokeDasharray="3 3"
                strokeOpacity={0.6}
              />
            ) : null}
            {visibleSeries.map((s) => {
              const color = seriesColor(s.originalIndex, s.color)
              const segments: Array<Array<{ x: number; y: number; idx: number; val: number }>> = []
              let cur: Array<{ x: number; y: number; idx: number; val: number }> = []
              s.values.forEach((v, idx) => {
                if (v === null || v === undefined) {
                  if (cur.length > 0) {
                    segments.push(cur)
                    cur = []
                  }
                } else {
                  cur.push({ x: xLinePos(idx), y: yPos(v), idx, val: v })
                }
              })
              if (cur.length > 0) segments.push(cur)
              return (
                <g key={s.originalIndex}>
                  {segments.map((seg, segIdx) => (
                    <g key={segIdx}>
                      {visual.kind === 'area' && seg.length >= 2 ? (
                        <polygon
                          points={`${seg[0].x},${zeroY} ${seg.map((p) => `${p.x},${p.y}`).join(' ')} ${seg[seg.length - 1].x},${zeroY}`}
                          fill={color}
                          fillOpacity={0.16}
                        />
                      ) : null}
                      {seg.length >= 2 ? (
                        <polyline
                          points={seg.map((p) => `${p.x},${p.y}`).join(' ')}
                          fill="none"
                          stroke={color}
                          strokeWidth={2.4}
                          strokeLinejoin="round"
                          strokeLinecap="round"
                        />
                      ) : null}
                      {seg.map((pt) => (
                        <circle
                          key={pt.idx}
                          cx={pt.x}
                          cy={pt.y}
                          r={hoveredIdx === pt.idx ? 5.2 : nCats <= 24 ? 3.8 : 2.5}
                          fill="var(--color-chat-surface)"
                          stroke={color}
                          strokeWidth={2}
                          className="visual-interactive-shape"
                        />
                      ))}
                    </g>
                  ))}
                </g>
              )
            })}
            {labels.map((_label, idx) => {
              const halfStep = nCats <= 1 ? plotW / 2 : plotW / (2 * (nCats - 1))
              const cx = xLinePos(idx)
              const rx = Math.max(leftPad, cx - halfStep)
              const rw = Math.min(leftPad + plotW, cx + halfStep) - rx
              return (
                <rect
                  key={`hit-${idx}`}
                  x={rx}
                  y={topPad}
                  width={Math.max(4, rw)}
                  height={plotH}
                  fill="transparent"
                  className="cursor-pointer"
                  onMouseEnter={(event) => triggerCategoryHover(idx, event)}
                />
              )
            })}
          </>
        ) : (
          labels.map((_label, catIdx) => {
            const pad = Math.min(groupW * 0.22, 22)
            const usableW = Math.max(6, groupW - pad)
            const colX = leftPad + catIdx * groupW
            const isHovered = hoveredIdx === catIdx

            if (visual.kind === 'stacked_bar') {
              const barW = Math.min(usableW, 56)
              const bx = colX + (groupW - barW) / 2
              let running = 0
              return (
                <g
                  key={catIdx}
                  onMouseEnter={(event) => triggerCategoryHover(catIdx, event)}
                >
                  <rect
                    x={colX + 2}
                    y={topPad}
                    width={Math.max(4, groupW - 4)}
                    height={plotH}
                    rx={4}
                    fill="var(--color-chat-line)"
                    fillOpacity={isHovered ? 0.2 : 0}
                    className="cursor-pointer"
                  />
                  {visibleSeries.map((s) => {
                    const val = s.values[catIdx]
                    if (val === null || val === undefined || val <= 0) return null
                    const y1 = yPos(running + val)
                    const y0 = yPos(running)
                    running += val
                    return (
                      <rect
                        key={s.originalIndex}
                        x={bx}
                        y={y1}
                        width={barW}
                        height={Math.max(1.5, y0 - y1)}
                        rx={2}
                        fill={seriesColor(s.originalIndex, s.color)}
                        className="visual-interactive-shape"
                      />
                    )
                  })}
                </g>
              )
            }

            const gap = nSer > 1 ? 3 : 0
            const barW = Math.min((usableW - gap * (nSer - 1)) / nSer, 50)
            const totalW = barW * nSer + gap * (nSer - 1)
            const startX = colX + (groupW - totalW) / 2
            return (
              <g
                key={catIdx}
                onMouseEnter={(event) => triggerCategoryHover(catIdx, event)}
              >
                <rect
                  x={colX + 2}
                  y={topPad}
                  width={Math.max(4, groupW - 4)}
                  height={plotH}
                  rx={4}
                  fill="var(--color-chat-line)"
                  fillOpacity={isHovered ? 0.2 : 0}
                  className="cursor-pointer"
                />
                {visibleSeries.map((s, sIdx) => {
                  const val = s.values[catIdx]
                  if (val === null || val === undefined) return null
                  const vy = yPos(val)
                  const top = Math.min(vy, zeroY)
                  const bh = Math.max(1.5, Math.abs(zeroY - vy))
                  return (
                    <rect
                      key={s.originalIndex}
                      x={startX + sIdx * (barW + gap)}
                      y={top}
                      width={barW}
                      height={bh}
                      rx={2.5}
                      fill={seriesColor(s.originalIndex, s.color)}
                      className="visual-interactive-shape"
                    />
                  )
                })}
              </g>
            )
          })
        )}

        {labels.map((label, idx) => {
          if (idx % labelStep !== 0 && idx !== nCats - 1) return null
          const cx = isLineLike ? xLinePos(idx) : leftPad + (idx + 0.5) * groupW
          const ly = topPad + plotH + 16
          return (
            <text
              key={`xl-${idx}`}
              x={cx}
              y={ly}
              textAnchor={rotateX ? 'end' : 'middle'}
              fontSize={10.5}
              fill="var(--color-chat-muted)"
              transform={rotateX ? `rotate(-32 ${cx} ${ly})` : undefined}
            >
              {truncate(label, rotateX ? 16 : 14)}
            </text>
          )
        })}
      </svg>

      <FloatingTooltip tooltip={tooltip} pointer={pointer} />
    </div>
  )
}

export function VisualCard({
  visual,
  citationTitles = {},
  onCitationClick,
}: {
  visual: AgentVisualSpec
  citationTitles?: Record<number, string>
  onCitationClick?: (index: number) => void
}) {
  const isChart = visual.kind !== 'table' && visual.kind !== 'kpi'
  const [view, setView] = useState<'chart' | 'table'>(visual.kind === 'table' ? 'table' : 'chart')
  const [hiddenSeries, setHiddenSeries] = useState<Set<number>>(() => new Set())
  const svgRef = useRef<SVGSVGElement | null>(null)

  const legendSeries =
    visual.kind === 'scatter'
      ? (visual.scatter_series ?? []).map((s, i) => ({
          name: s.name,
          color: seriesColor(i, s.color),
          index: i,
        }))
      : visual.kind !== 'pie' && visual.kind !== 'donut' && visual.kind !== 'table' && visual.kind !== 'kpi'
        ? (visual.series ?? []).map((s, i) => ({
            name: s.name,
            color: seriesColor(i, s.color),
            index: i,
          }))
        : []

  const toggleSeries = (idx: number) => {
    setHiddenSeries((prev) => {
      const next = new Set(prev)
      if (next.has(idx)) {
        next.delete(idx)
      } else if (next.size < legendSeries.length - 1) {
        next.add(idx)
      }
      return next
    })
  }

  const tableView = useMemo(() => tabularDataOf(visual), [visual])

  return (
    <section className="visual-card" aria-label={visual.title}>
      <header className="visual-card-header">
        <div className="visual-card-titles">
          <div className="visual-card-title-row">
            <h4 className="visual-card-title">{visual.title}</h4>
            {visual.unit ? <span className="visual-unit-chip">{visual.unit}</span> : null}
          </div>
          {visual.subtitle ? <p className="visual-card-subtitle">{visual.subtitle}</p> : null}
        </div>
        <div className="visual-card-actions">
          {isChart ? (
            <button
              type="button"
              className="visual-action-btn"
              onClick={() => setView((v) => (v === 'chart' ? 'table' : 'chart'))}
              title={view === 'chart' ? 'View data table' : 'View chart'}
            >
              {view === 'chart' ? (
                <>
                  <Table2 size={12} aria-hidden="true" />
                  <span>Data</span>
                </>
              ) : (
                <>
                  <BarChart3 size={12} aria-hidden="true" />
                  <span>Chart</span>
                </>
              )}
            </button>
          ) : null}
          {isChart && view === 'chart' ? (
            <button
              type="button"
              className="visual-action-btn"
              onClick={() => {
                if (svgRef.current !== null) exportSvgAsPng(svgRef.current, visual.title)
              }}
              title="Export chart as PNG"
            >
              <Download size={12} aria-hidden="true" />
              <span>PNG</span>
            </button>
          ) : null}
          <button
            type="button"
            className="visual-action-btn"
            onClick={() => exportCsv(visual)}
            title="Export data as CSV"
          >
            <Download size={12} aria-hidden="true" />
            <span>CSV</span>
          </button>
          <button
            type="button"
            className="visual-action-btn"
            onClick={() => void exportXlsx(visual)}
            title="Export data as Excel workbook"
          >
            <Download size={12} aria-hidden="true" />
            <span>XLSX</span>
          </button>
        </div>
      </header>

      {isChart && view === 'chart' && legendSeries.length > 1 ? (
        <div className="visual-legend" role="group" aria-label="Toggle series">
          {legendSeries.map((item) => {
            const hidden = hiddenSeries.has(item.index)
            return (
              <button
                key={item.index}
                type="button"
                className={`visual-legend-item${hidden ? ' visual-legend-item-hidden' : ''}`}
                aria-pressed={!hidden}
                onClick={() => toggleSeries(item.index)}
              >
                <span className="visual-dot" style={{ background: item.color }} />
                <span>{item.name}</span>
              </button>
            )
          })}
        </div>
      ) : null}

      <div className="visual-card-body">
        {visual.kind === 'kpi' ? (
          <div className="visual-kpi-grid">
            {(visual.metrics ?? []).map((metric, idx) => (
              <div className="visual-kpi-tile" key={idx}>
                <span className="visual-kpi-label">{metric.label}</span>
                <strong className="visual-kpi-value font-mono">{metric.value}</strong>
                {metric.delta || metric.note ? (
                  <div className="visual-kpi-meta">
                    {metric.delta ? (
                      <span
                        className={`visual-kpi-delta visual-kpi-delta-${metric.tone ?? 'neutral'}`}
                      >
                        {metric.delta}
                      </span>
                    ) : null}
                    {metric.note ? <span className="visual-kpi-note">{metric.note}</span> : null}
                  </div>
                ) : null}
              </div>
            ))}
          </div>
        ) : view === 'table' || visual.kind === 'table' ? (
          <InteractiveTable
            columns={tableView.columns}
            rows={tableView.rows}
            unit={visual.unit}
          />
        ) : (
          <InteractiveSvgChart
            visual={visual}
            hiddenSeries={hiddenSeries}
            svgRef={svgRef}
          />
        )}
      </div>

      {visual.footnote || (visual.citations && visual.citations.length > 0) ? (
        <footer className="visual-card-footer">
          {visual.footnote ? <span className="visual-footnote">{visual.footnote}</span> : <span />}
          {visual.citations && visual.citations.length > 0 ? (
            <span className="visual-citations">
              {visual.citations.map((idx) =>
                onCitationClick ? (
                  <button
                    key={idx}
                    type="button"
                    className="retriv-cite"
                    title={citationTitles[idx]}
                    onClick={() => onCitationClick(idx)}
                  >
                    [{idx}]
                  </button>
                ) : (
                  <span key={idx} className="retriv-cite">
                    [{idx}]
                  </span>
                ),
              )}
            </span>
          ) : null}
        </footer>
      ) : null}
    </section>
  )
}
