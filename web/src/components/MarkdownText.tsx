import {
  isValidElement,
  memo,
  useCallback,
  useDeferredValue,
  useEffect,
  useMemo,
  useRef,
  type ReactNode,
} from 'react'
import remarkGfm from 'remark-gfm'
import ReactMarkdown from 'react-markdown'

const FENCE = /^\s{0,3}(`{3,}|~{3,})/

function linkCitations(
  markdown: string,
  citations: number[],
  prefix: string,
): string {
  if (citations.length === 0) return markdown
  const allowed = new Set(citations)
  return markdown
    .split(/(```[\s\S]*?```|`[^`]*`)/g)
    .map((part, index) =>
      index % 2 === 1
        ? part
        : part.replace(/\[(\d+)\]/g, (whole, raw: string) =>
            allowed.has(Number.parseInt(raw, 10))
              ? `[[${raw}]](#${prefix}-${raw})`
              : whole,
          ),
    )
    .join('')
}

function textOf(node: ReactNode): string {
  if (typeof node === 'string' || typeof node === 'number') return String(node)
  if (Array.isArray(node)) return node.map(textOf).join('')
  if (isValidElement<{ children?: ReactNode }>(node)) return textOf(node.props.children)
  return ''
}

/**
 * Splits Markdown into top-level blocks on blank lines while keeping fenced
 * code blocks and GFM tables intact. Blank lines inside a fence never split a
 * block, so a partially streamed code block stays one unit.
 */
export function splitMarkdownBlocks(markdown: string): string[] {
  if (markdown.trim() === '') return []
  const lines = markdown.split(/\r?\n/)
  const blocks: string[] = []
  let current: string[] = []
  let fence: string | null = null

  const flush = () => {
    if (current.length === 0) return
    // Keep the block verbatim: indentation and trailing double-spaces are
    // meaningful in Markdown (code blocks, hard line breaks).
    const block = current.join('\n')
    if (block.trim() !== '') blocks.push(block)
    current = []
  }

  for (const line of lines) {
    const fenceMatch = FENCE.exec(line)
    if (fenceMatch !== null) {
      const marker = fenceMatch[1]
      if (fence === null) {
        fence = marker
      } else if (
        marker[0] === fence[0] &&
        marker.length >= fence.length &&
        line.trim().replace(/[`~]/g, '') === ''
      ) {
        fence = null
      }
      current.push(line)
      continue
    }

    if (fence === null && line.trim() === '') {
      flush()
      continue
    }

    current.push(line)
  }

  flush()
  return blocks
}

interface MarkdownBlockProps {
  text: string
  citations: number[]
  citationPrefix: string
  citationTitles: Record<number, string>
  onCitationClick?: (index: number) => void
}

function sameCitations(left: number[], right: number[]): boolean {
  if (left === right) return true
  if (left.length !== right.length) return false
  return left.every((value, index) => value === right[index])
}

function sameTitles(
  left: Record<number, string>,
  right: Record<number, string>,
): boolean {
  if (left === right) return true
  const leftKeys = Object.keys(left)
  const rightKeys = Object.keys(right)
  if (leftKeys.length !== rightKeys.length) return false
  return leftKeys.every((key) => left[Number(key)] === right[Number(key)])
}

function blockPropsEqual(
  previous: MarkdownBlockProps,
  next: MarkdownBlockProps,
): boolean {
  return (
    previous.text === next.text &&
    previous.citationPrefix === next.citationPrefix &&
    previous.onCitationClick === next.onCitationClick &&
    sameCitations(previous.citations, next.citations) &&
    sameTitles(previous.citationTitles, next.citationTitles)
  )
}

const MarkdownBlock = memo(function MarkdownBlock({
  text,
  citations,
  citationPrefix,
  citationTitles,
  onCitationClick,
}: MarkdownBlockProps) {
  return (
    <ReactMarkdown
      remarkPlugins={[remarkGfm]}
      components={{
        a: ({ href, children, node: _node, ...props }) => {
          if (href?.startsWith(`#${citationPrefix}-`)) {
            const index = Number.parseInt(href.slice(href.lastIndexOf('-') + 1), 10)
            return (
              <a
                {...props}
                href={href}
                className="retriv-cite"
                title={citationTitles[index]}
                onClick={(event) => {
                  event.preventDefault()
                  if (onCitationClick !== undefined) {
                    onCitationClick(index)
                    return
                  }
                  const chip = document.getElementById(href.slice(1))
                  if (chip === null) return
                  chip.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' })
                  chip.classList.remove('chat-citation-flash')
                  void chip.offsetWidth
                  chip.classList.add('chat-citation-flash')
                  window.setTimeout(
                    () => chip.classList.remove('chat-citation-flash'),
                    1200,
                  )
                }}
              >
                {children}
              </a>
            )
          }
          return (
            <a {...props} href={href} target="_blank" rel="noreferrer">
              {children}
            </a>
          )
        },
        table: ({ children, node: _node, ...props }) => (
          <div className="retriv-table-wrap">
            <table {...props}>{children}</table>
          </div>
        ),
        td: ({ children, node: _node, ...props }) => {
          const label = textOf(children).trim().toUpperCase()
          const tone = label.startsWith('OVER')
            ? 'chat-status-over'
            : label === 'WITHIN'
              ? 'chat-status-within'
              : undefined
          return (
            <td {...props} className={tone}>
              {children}
            </td>
          )
        },
      }}
    >
      {linkCitations(text, citations, citationPrefix)}
    </ReactMarkdown>
  )
}, blockPropsEqual)

export function MarkdownText({
  text,
  citations = [],
  citationPrefix = 'citation',
  citationTitles = {},
  onCitationClick,
  streaming = false,
}: {
  text: string
  citations?: number[]
  citationPrefix?: string
  citationTitles?: Record<number, string>
  onCitationClick?: (index: number) => void
  streaming?: boolean
}) {
  // Only split while streaming: the settled answer stays a single parse so
  // reference-style links and other cross-block syntax keep working.
  const blocks = useMemo(
    () => (streaming ? splitMarkdownBlocks(text) : []),
    [streaming, text],
  )
  const tail = blocks.length > 0 ? blocks[blocks.length - 1] : ''
  const deferredTail = useDeferredValue(tail)

  // Keep the handler identity stable so memoized blocks are not invalidated by
  // a parent that re-creates its callback on every stream delta.
  const citationClickRef = useRef(onCitationClick)
  useEffect(() => {
    citationClickRef.current = onCitationClick
  }, [onCitationClick])
  const handleCitationClick = useCallback((index: number) => {
    citationClickRef.current?.(index)
  }, [])

  const shared = {
    citations,
    citationPrefix,
    citationTitles,
    onCitationClick:
      onCitationClick === undefined ? undefined : handleCitationClick,
  }

  return (
    <div className="retriv-md">
      {streaming ? (
        <>
          {blocks.slice(0, -1).map((block, index) => (
            <MarkdownBlock key={index} text={block} {...shared} />
          ))}
          {blocks.length === 0 ? null : (
            <MarkdownBlock key={blocks.length - 1} text={deferredTail} {...shared} />
          )}
          <span className="chat-stream-cursor" aria-hidden="true" />
        </>
      ) : (
        <MarkdownBlock text={text} {...shared} />
      )}
    </div>
  )
}
