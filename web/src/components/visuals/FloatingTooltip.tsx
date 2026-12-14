export interface TooltipState {
  heading: string
  lines: Array<{ color?: string; label: string; value: string }>
}

export interface PointerPos {
  x: number
  y: number
  stageW: number
  stageH: number
}

export function FloatingTooltip({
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
