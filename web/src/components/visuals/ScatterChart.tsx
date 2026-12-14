import type { AgentVisualSpec } from '../../types'
import { formatNumber, niceTicks, seriesColor } from '../../lib/visualExport'
import { ChartStage } from './ChartStage'
import { useChartInteraction } from './useChartInteraction'

export function ScatterChart({
  visual,
  svgRef,
  hiddenSeries,
}: {
  visual: AgentVisualSpec
  svgRef: React.RefObject<SVGSVGElement | null>
  hiddenSeries: Set<number>
}) {
  const { stageRef, tooltip, pointer, setTooltip, updatePointer, clearHover } = useChartInteraction()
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
    </ChartStage>
  )
}
