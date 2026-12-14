import { FloatingTooltip, type PointerPos, type TooltipState } from './FloatingTooltip'

export function ChartStage({
  stageRef,
  updatePointer,
  clearHover,
  tooltip,
  pointer,
  children,
}: {
  stageRef: React.RefObject<HTMLDivElement | null>
  updatePointer: (event: React.MouseEvent) => void
  clearHover: () => void
  tooltip: TooltipState | null
  pointer: PointerPos | null
  children: React.ReactNode
}) {
  return (
    <div
      ref={stageRef}
      className="visual-chart-stage"
      onMouseMove={updatePointer}
      onMouseLeave={clearHover}
    >
      {children}
      <FloatingTooltip tooltip={tooltip} pointer={pointer} />
    </div>
  )
}
