import type { AgentVisualSpec } from '../../types'
import { PALETTE, formatNumber, truncate } from '../../lib/visualExport'
import { ChartStage } from './ChartStage'
import { useChartInteraction } from './useChartInteraction'

export function PieChart({
  visual,
  svgRef,
}: {
  visual: AgentVisualSpec
  svgRef: React.RefObject<SVGSVGElement | null>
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
  const sliceGeometry: Array<{ start: number; end: number; sweep: number }> = []
  {
    let cursor = -Math.PI / 2
    for (const slice of slices) {
      const sweep = (slice.value / total) * Math.PI * 2
      sliceGeometry.push({ start: cursor, end: cursor + sweep, sweep })
      cursor += sweep
    }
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
        {slices.map((slice, idx) => {
          const { start, end, sweep } = sliceGeometry[idx]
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
    </ChartStage>
  )
}
