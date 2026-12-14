import { useMemo, useState } from 'react'
import { ArrowDown, ArrowUp, Search } from 'lucide-react'
import type { TableCell, TableColumn } from '../../types'
import { formatCell } from '../../lib/visualExport'

export function InteractiveTable({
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
