import type { AgentVisualSpec } from '../../types'
import { formatNumber, niceTicks, seriesColor, truncate } from '../../lib/visualExport'
import { ChartStage } from './ChartStage'
import { useChartInteraction } from './useChartInteraction'

export function HorizontalBarChart({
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
    </ChartStage>
  )
}
