import { useRef, useState } from 'react'
import type { PointerPos, TooltipState } from './FloatingTooltip'

export function useChartInteraction() {
  const stageRef = useRef<HTMLDivElement | null>(null)
  const [tooltip, setTooltip] = useState<TooltipState | null>(null)
  const [pointer, setPointer] = useState<PointerPos | null>(null)
  const [hoveredIdx, setHoveredIdx] = useState<number | null>(null)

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

  return {
    stageRef,
    tooltip,
    pointer,
    hoveredIdx,
    setHoveredIdx,
    setTooltip,
    updatePointer,
    clearHover,
  }
}
