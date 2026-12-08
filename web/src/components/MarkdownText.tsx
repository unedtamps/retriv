import { isValidElement, type ReactNode } from 'react'
import remarkGfmModule from 'remark-gfm'
import ReactMarkdown from 'react-markdown'

// The plugin ships as an ESM default export; depending on the transform in
// front of it the named shape may not survive, so unwrap it once here.
const remarkGfm =
  typeof remarkGfmModule === 'function'
    ? remarkGfmModule
    : (remarkGfmModule as unknown as { default: typeof remarkGfmModule }).default

function linkCitations(
  markdown: string,
  citations: number[],
  prefix: string,
): string {
  if (citations.length === 0) return markdown
  const allowed = new Set(citations)
  // Split on fenced and inline code first: a snippet is data, not prose, and
  // rewriting its brackets would corrupt it.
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

export function MarkdownText({
  text,
  citations = [],
  citationPrefix = 'citation',
  citationTitles = {},
  onCitationClick,
}: {
  text: string
  citations?: number[]
  citationPrefix?: string
  citationTitles?: Record<number, string>
  onCitationClick?: (index: number) => void
}) {
  return (
    <div className="retriv-md">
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
    </div>
  )
}
