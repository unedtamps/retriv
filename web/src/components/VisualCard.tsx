import { useMemo, useRef, useState } from 'react'
import { BarChart3, Download, Table2 } from 'lucide-react'
import type { AgentVisualSpec } from '../types'
import {
  exportCsv,
  exportSvgAsPng,
  exportXlsx,
  seriesColor,
  tabularDataOf,
} from '../lib/visualExport'
import { InteractiveSvgChart } from './visuals/InteractiveSvgChart'
import { InteractiveTable } from './visuals/InteractiveTable'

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
