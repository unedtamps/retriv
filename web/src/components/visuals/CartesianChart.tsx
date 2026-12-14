import type { AgentVisualSpec } from '../../types'
import { formatNumber, niceTicks, seriesColor, truncate } from '../../lib/visualExport'
import { ChartStage } from './ChartStage'
import { useChartInteraction } from './useChartInteraction'

export function CartesianChart({
  visual,
  svgRef,
  hiddenSeries,
}: {
  visual: AgentVisualSpec
  svgRef: React.RefObject<SVGSVGElement | null>
  hiddenSeries: Set<number>
}) {
  const {
    stageRef,
    tooltip,
    pointer,
    hoveredIdx,
    setHoveredIdx,
    setTooltip,
    updatePointer,
    clearHover,
  } = useChartInteraction()
  const labels = visual.labels ?? []
  const allSeries = visual.series ?? []
  const visibleSeries = allSeries
    .map((s, originalIndex) => ({ ...s, originalIndex }))
    .filter((s) => !hiddenSeries.has(s.originalIndex))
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
    <ChartStage
      stageRef={stageRef}
      updatePointer={updatePointer}
      clearHover={clearHover}
      tooltip={tooltip}
      pointer={pointer}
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
    </ChartStage>
  )
}
