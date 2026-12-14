import type { AgentVisualSpec } from '../../types'
import { CartesianChart } from './CartesianChart'
import { HorizontalBarChart } from './HorizontalBarChart'
import { PieChart } from './PieChart'
import { ScatterChart } from './ScatterChart'

export function InteractiveSvgChart({
  visual,
  hiddenSeries,
  svgRef,
}: {
  visual: AgentVisualSpec
  hiddenSeries: Set<number>
  svgRef: React.RefObject<SVGSVGElement | null>
}) {
  if (visual.kind === 'pie' || visual.kind === 'donut') {
    return <PieChart visual={visual} svgRef={svgRef} />
  }
  if (visual.kind === 'horizontal_bar') {
    return <HorizontalBarChart visual={visual} svgRef={svgRef} hiddenSeries={hiddenSeries} />
  }
  if (visual.kind === 'scatter') {
    return <ScatterChart visual={visual} svgRef={svgRef} hiddenSeries={hiddenSeries} />
  }
  return <CartesianChart visual={visual} svgRef={svgRef} hiddenSeries={hiddenSeries} />
}
