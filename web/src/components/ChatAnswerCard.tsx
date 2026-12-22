import { lazy, Suspense, useId, useState } from 'react'
import { ChevronDown, FileText } from 'lucide-react'
import type { ToolStep } from '../hooks/useAgentConversation'
import type { AgentChatSource, AgentVisualSpec } from '../types'
import { VisualCard } from './VisualCard'

const MarkdownText = lazy(() => import('./MarkdownText').then((m) => ({ default: m.MarkdownText })))

export interface CitationTarget {
  documentId: string
  workspaceId?: string
  filename: string
  page?: number
  ordinal?: number
}

interface ChatAnswerCardProps {
  calls: ToolStep[]
  texts: string[]
  sources?: AgentChatSource[]
  visuals?: AgentVisualSpec[]
  streaming: boolean
  busy: boolean
  errors: string[]
  multiWorkspace?: boolean
  onOpenSource?: (target: CitationTarget) => void
}

interface SourceRef {
  index: number
  filename: string
  ordinal?: number
  page?: number
  documentId?: string
  workspaceId?: string
}

const SOURCE_LINE = /^\[(\d+)\]\s+filename=("(?:\\.|[^"\\])*")(.*)$/gm

function parseSources(calls: ToolStep[]): SourceRef[] {
  const seen = new Set<string>()
  const sources: SourceRef[] = []
  for (const call of calls) {
    for (const match of call.preview.matchAll(SOURCE_LINE)) {
      const index = Number.parseInt(match[1], 10)
      let filename = match[2]
      try {
        filename = JSON.parse(filename) as string
      } catch {
        filename = filename.replace(/^"|"$/g, '')
      }
      const rest = match[3]
      const ordinalMatch = /\bordinal=(\d+)/.exec(rest)
      const pageMatch = /\b(?:page_number|pages)=(\d+)/.exec(rest)
      const documentMatch = /\bdocument_id=([0-9a-fA-F-]{36})/.exec(rest)
      const workspaceMatch = /\bworkspace_id=([0-9a-fA-F-]{36})/.exec(rest)
      const source: SourceRef = {
        index,
        filename,
        ordinal: ordinalMatch === null ? undefined : Number.parseInt(ordinalMatch[1], 10),
        page: pageMatch === null ? undefined : Number.parseInt(pageMatch[1], 10),
        documentId: documentMatch?.[1],
        workspaceId: workspaceMatch?.[1],
      }
      const key = `${source.documentId ?? source.filename}:${source.ordinal ?? source.index}`
      if (seen.has(key)) continue
      seen.add(key)
      sources.push(source)
    }
  }
  return sources.sort((left, right) => left.index - right.index)
}

function serverSources(sources: AgentChatSource[]): SourceRef[] {
  return sources
    .map((source) => ({
      index: source.index,
      filename: source.filename ?? 'unknown',
      ordinal: source.ordinal,
      page: source.page_numbers?.[0],
      documentId: source.document_id,
      workspaceId: source.workspace_id,
    }))
    .sort((left, right) => left.index - right.index)
}

function citationTarget(source: SourceRef): CitationTarget | null {
  if (source.documentId === undefined) return null
  return {
    documentId: source.documentId,
    workspaceId: source.workspaceId,
    filename: source.filename,
    page: source.page,
    ordinal: source.ordinal,
  }
}

function citationLocation(source: SourceRef): string {
  const extension = source.filename.toLowerCase().split('.').pop() ?? ''
  if (['csv', 'xlsx', 'json'].includes(extension) && source.ordinal !== undefined) {
    return `row ${source.ordinal}`
  }
  if (source.page !== undefined) return `page ${source.page}`
  if (source.ordinal !== undefined) return `source ${source.index}`
  return `source ${source.index}`
}

function argumentSummary(call: ToolStep): string {
  const preferred = ['title', 'query', 'pattern', 'sql', 'document_id', 'ref', 'start_ordinal']
  const found = preferred
    .map((key) => [key, call.arguments[key]] as const)
    .find(([, value]) => value !== undefined && value !== null)
  if (found === undefined) return ''
  const [key, value] = found
  if (key === 'document_id' && typeof value === 'string') {
    return `DOC-${value.replaceAll('-', '').slice(-4).toUpperCase()}`
  }
  const text = String(value).replace(/\s+/g, ' ').trim()
  return text.length > 84 ? `${text.slice(0, 81)}…` : text
}

function formatDuration(call: ToolStep, running: boolean): string {
  if (running) return 'running'
  if (call.durationMs === undefined) return ''
  return `${(call.durationMs / 1000).toFixed(1)}s`
}

const TABLE_SEPARATOR_RE = /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/

function normalizeTableText(value: unknown): string {
  if (value === null || value === undefined) return ''
  return String(value)
    .toLowerCase()
    .replace(/\[(\d+)\]/g, '')
    .replace(/[*_`~]/g, '')
    .replace(/[^a-z0-9]+/g, ' ')
    .trim()
}

function splitMarkdownTableRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, '').replace(/\|$/, '')
  return trimmed.split('|').map((cell) => cell.trim())
}

function matchesTableVisual(
  headers: string[],
  rows: string[][],
  visual: AgentVisualSpec,
): boolean {
  if (visual.kind !== 'table') return false
  const visualHeaders = (visual.columns ?? []).map((col) => normalizeTableText(col.label))
  const mdHeaders = headers.map((header) => normalizeTableText(header))

  if (visualHeaders.length >= 2 && visualHeaders.length === mdHeaders.length) {
    let matchedHeaders = 0
    for (let i = 0; i < visualHeaders.length; i += 1) {
      const vh = visualHeaders[i]
      const mh = mdHeaders[i]
      if (vh !== '' && mh !== '' && (vh === mh || vh.includes(mh) || mh.includes(vh))) {
        matchedHeaders += 1
      }
    }
    if (matchedHeaders >= Math.ceil(visualHeaders.length / 2)) {
      return true
    }
  }

  const visualFirstCells = new Set(
    (visual.rows ?? [])
      .map((row) => normalizeTableText(row[0]))
      .filter((cell) => cell !== ''),
  )
  if (visualFirstCells.size === 0 || rows.length === 0) return false
  let matchedRows = 0
  for (const row of rows) {
    const first = normalizeTableText(row[0])
    if (first !== '' && visualFirstCells.has(first)) {
      matchedRows += 1
    }
  }
  return matchedRows >= Math.ceil(rows.length / 2)
}

export function stripDuplicateVisualTables(
  markdown: string,
  visuals: AgentVisualSpec[],
): string {
  const tableVisuals = visuals.filter((visual) => visual.kind === 'table')
  if (tableVisuals.length === 0 || !markdown.includes('|')) return markdown

  const lines = markdown.split('\n')
  const output: string[] = []
  let inFence = false
  let i = 0

  while (i < lines.length) {
    const line = lines[i]
    if (/^\s*(```|~~~)/.test(line)) {
      inFence = !inFence
      output.push(line)
      i += 1
      continue
    }

    if (
      !inFence &&
      i + 1 < lines.length &&
      line.includes('|') &&
      TABLE_SEPARATOR_RE.test(lines[i + 1])
    ) {
      const headers = splitMarkdownTableRow(line)
      if (headers.length >= 2) {
        const bodyRows: string[][] = []
        let end = i + 2
        while (end < lines.length && lines[end].includes('|') && lines[end].trim() !== '') {
          bodyRows.push(splitMarkdownTableRow(lines[end]))
          end += 1
        }
        if (
          bodyRows.length > 0 &&
          tableVisuals.some((visual) => matchesTableVisual(headers, bodyRows, visual))
        ) {
          i = end
          continue
        }
      }
    }

    output.push(line)
    i += 1
  }

  return output.join('\n').replace(/\n{3,}/g, '\n\n').trim()
}

export function ChatAnswerCard({
  calls,
  texts,
  sources: citedSources,
  visuals = [],
  streaming,
  busy,
  errors,
  multiWorkspace = false,
  onOpenSource,
}: ChatAnswerCardProps) {
  const [trailOpen, setTrailOpen] = useState(false)
  const [sourcesOpen, setSourcesOpen] = useState(true)
  const citationPrefix = `citation-${useId().replaceAll(':', '')}`
  const rawAnswer = texts.join('\n\n')
  const answer = streaming ? rawAnswer : stripDuplicateVisualTables(rawAnswer, visuals)
  const hasAnswer = answer.trim() !== ''
  const sources =
    citedSources === undefined ? parseSources(calls) : serverSources(citedSources)
  const lastCall = calls[calls.length - 1]
  const running = busy && lastCall !== undefined && lastCall.preview === ''
  const totalMs = calls.reduce((total, call) => total + (call.durationMs ?? 0), 0)
  const totalDuration = totalMs > 0 ? `${(totalMs / 1000).toFixed(1)}s` : ''

  const citationTitles = Object.fromEntries(
    sources.map((source) => [
      source.index,
      `${source.filename}, ${citationLocation(source)}`,
    ]),
  )

  const revealCitation = (index: number) => {
    setSourcesOpen(true)
    window.setTimeout(() => {
      const chip = document.getElementById(`${citationPrefix}-${index}`)
      if (chip === null) return
      chip.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' })
      chip.classList.remove('chat-citation-flash')
      void chip.offsetWidth
      chip.classList.add('chat-citation-flash')
      window.setTimeout(() => chip.classList.remove('chat-citation-flash'), 1200)
    }, 0)
  }

  const openOrRevealCitation = (index: number) => {
    const source = sources.find((entry) => entry.index === index)
    const target = source === undefined ? null : citationTarget(source)
    if (target !== null && onOpenSource !== undefined) {
      onOpenSource(target)
      return
    }
    revealCitation(index)
  }

  const hasProvenance = calls.length > 0 || sources.length > 0

  return (
    <article className="chat-answer-card" aria-label="Answer">
      <div className="chat-answer-body">
        {visuals.length === 0 ? null : (
          <div className="chat-visuals">
            {visuals.map((visual, index) => (
              <VisualCard
                key={visual.id ?? `${visual.kind}-${visual.title}-${index}`}
                visual={visual}
                citationTitles={citationTitles}
                onCitationClick={sources.length > 0 ? openOrRevealCitation : undefined}
              />
            ))}
          </div>
        )}

        {hasAnswer ? (
          <div className="chat-answer-md">
            <Suspense
              fallback={
                <p className="chat-answer-stream">
                  {answer}
                  {streaming ? (
                    <span className="chat-stream-cursor" aria-hidden="true" />
                  ) : null}
                </p>
              }
            >
              <MarkdownText
                text={answer}
                streaming={streaming}
                citations={sources.map((source) => source.index)}
                citationPrefix={citationPrefix}
                citationTitles={citationTitles}
                onCitationClick={openOrRevealCitation}
              />
            </Suspense>
          </div>
        ) : (
          <p className="chat-working" role="status">
            <span className="chat-working-dot" aria-hidden="true" />
            {busy
              ? multiWorkspace
                ? 'Reading your workspaces…'
                : 'Reading the workspace…'
              : 'No answer was returned.'}
          </p>
        )}

        {errors.map((error, index) => (
          <p className="chat-error" key={index} role="alert">
            {error}
          </p>
        ))}
      </div>

      {hasProvenance ? (
        <div className="chat-provenance">
          <div className="chat-provenance-controls">
            {sources.length === 0 ? null : (
              <div aria-label="Sources">
                <button
                  type="button"
                  className="chat-sources-summary"
                  aria-expanded={sourcesOpen}
                  onClick={() => setSourcesOpen((open) => !open)}
                >
                  <FileText aria-hidden="true" size={13} strokeWidth={1.65} className="chat-sources-icon" />
                  <span className="chat-tool-name">
                    {sources.length} source{sources.length === 1 ? '' : 's'}
                  </span>
                  <ChevronDown
                    aria-hidden="true"
                    size={13}
                    strokeWidth={1.65}
                    className={`chat-tool-chevron${sourcesOpen ? ' chat-tool-chevron-open' : ''}`}
                  />
                </button>
              </div>
            )}

            {calls.length === 0 ? null : (
              <div aria-label="Tool activity">
                <button
                  type="button"
                  className="chat-tool-summary"
                  aria-expanded={trailOpen}
                  onClick={() => setTrailOpen((open) => !open)}
                >
                  <span
                    className={`chat-tool-dot ${running ? 'chat-tool-dot-running' : ''}`}
                    aria-hidden="true"
                  />
                  <span className="chat-tool-name">
                    {running
                      ? lastCall.name
                      : `${calls.length} tool call${calls.length === 1 ? '' : 's'}`}
                  </span>
                  {running ? <span className="chat-tool-arg">running</span> : null}
                  {running || totalDuration === '' ? null : (
                    <span className="chat-tool-time">{totalDuration}</span>
                  )}
                  <ChevronDown
                    aria-hidden="true"
                    size={13}
                    strokeWidth={1.65}
                    className={`chat-tool-chevron${trailOpen ? ' chat-tool-chevron-open' : ''}`}
                  />
                </button>
              </div>
            )}
          </div>

          {trailOpen && calls.length > 0 ? (
            <div className="chat-tool-list">
              {calls.map((call, index) => {
                const callRunning = running && index === calls.length - 1
                const summary = argumentSummary(call)
                const duration = formatDuration(call, callRunning)
                return (
                  <div
                    className="chat-tool-row"
                    key={`${call.name}-${index}`}
                    title={JSON.stringify(call.arguments)}
                  >
                    <span
                      className={`chat-tool-dot ${callRunning ? 'chat-tool-dot-running' : ''}`}
                      aria-hidden="true"
                    />
                    <span className="chat-tool-name">{call.name}</span>
                    {summary === '' ? null : <span className="chat-tool-arg">“{summary}”</span>}
                    {duration === '' ? null : <span className="chat-tool-time">{duration}</span>}
                  </div>
                )
              })}
            </div>
          ) : null}

          {sourcesOpen && sources.length > 0 ? (
            <div className="chat-citations" aria-label="Cited sources">
              {sources.map((source) => {
                const target = citationTarget(source)
                const label = `${source.filename}, ${citationLocation(source)}`
                const content = (
                  <>
                    <FileText aria-hidden="true" size={12} strokeWidth={1.65} className="chat-sources-icon" />
                    <span className="chat-citation-index">[{source.index}]</span>
                    <span>{label}</span>
                  </>
                )
                const key = `${source.documentId ?? source.filename}-${source.ordinal ?? source.index}`
                if (target === null || onOpenSource === undefined) {
                  return (
                    <span
                      className="chat-citation"
                      id={`${citationPrefix}-${source.index}`}
                      key={key}
                    >
                      {content}
                    </span>
                  )
                }
                return (
                  <button
                    type="button"
                    className="chat-citation chat-citation-open"
                    id={`${citationPrefix}-${source.index}`}
                    key={key}
                    title={`Open ${source.filename}`}
                    aria-label={`Open ${label}`}
                    onClick={() => onOpenSource(target)}
                  >
                    {content}
                  </button>
                )
              })}
            </div>
          ) : null}
        </div>
      ) : null}
    </article>
  )
}
