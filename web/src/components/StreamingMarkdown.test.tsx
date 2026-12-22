import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { ChatAnswerCard } from './ChatAnswerCard'
import { MarkdownText, splitMarkdownBlocks } from './MarkdownText'
import type { AgentVisualSpec } from '../types'

const TABLE_MARKDOWN = ['| Region | Revenue |', '| --- | --- |', '| APAC | 420 |', '| EMEA | 380 |'].join('\n')

const REGION_VISUAL: AgentVisualSpec = {
  id: 'vis-region',
  kind: 'table',
  title: 'Regional Breakdown',
  columns: [{ label: 'Region', align: 'left' }, { label: 'Revenue', align: 'right' }],
  rows: [
    ['APAC', 420],
    ['EMEA', 380],
  ],
}

describe('splitMarkdownBlocks', () => {
  it('splits paragraphs, headings and tables on blank lines', () => {
    const markdown = ['## Summary', '', 'First paragraph.', '', 'Second paragraph.', '', TABLE_MARKDOWN].join(
      '\n',
    )

    expect(splitMarkdownBlocks(markdown)).toEqual([
      '## Summary',
      'First paragraph.',
      'Second paragraph.',
      TABLE_MARKDOWN,
    ])
  })

  it('returns an empty list for blank input', () => {
    expect(splitMarkdownBlocks('')).toEqual([])
    expect(splitMarkdownBlocks('  \n\n\t\n')).toEqual([])
  })

  it('preserves blank lines inside backtick fenced code blocks', () => {
    const fence = ['```ts', 'const a = 1', '', 'const b = 2', '```'].join('\n')
    expect(splitMarkdownBlocks(`${fence}\n\nAfter the code.`)).toEqual([
      fence,
      'After the code.',
    ])
  })

  it('preserves blank lines inside tilde fenced code blocks', () => {
    const fence = ['~~~', 'line one', '', 'line two', '~~~'].join('\n')
    expect(splitMarkdownBlocks(`${fence}\n\nTail.`)).toEqual([fence, 'Tail.'])
  })

  it('keeps an unclosed fence streaming as a single block', () => {
    const partial = ['```', 'partial output', '', 'more code'].join('\n')
    expect(splitMarkdownBlocks(partial)).toEqual([partial])
  })
})

describe('MarkdownText streaming', () => {
  it('renders live headings, bold text and tables instead of raw markdown syntax', () => {
    const { container } = render(
      <MarkdownText
        streaming
        text={['## Live answer', '', 'A **strong** claim.', '', TABLE_MARKDOWN].join('\n')}
      />,
    )

    expect(screen.getByRole('heading', { level: 2 })).toHaveTextContent('Live answer')
    expect(screen.getByText('strong').tagName).toBe('STRONG')
    expect(screen.getByRole('table')).toBeInTheDocument()
    expect(screen.getByText('APAC')).toBeInTheDocument()

    expect(container.querySelector('.chat-stream-cursor')).not.toBeNull()
    expect(container.textContent).not.toContain('##')
    expect(container.textContent).not.toContain('| ---')
  })

  it('escapes raw HTML while streaming', () => {
    const { container } = render(
      <MarkdownText streaming text={'Before\n\n<script>alert(1)</script>\n\nAfter'} />,
    )

    expect(container.querySelector('script')).toBeNull()
    expect(container.innerHTML).not.toContain('<script')
    expect(container.textContent).toContain('alert(1)')
  })

  it('does not render the cursor once streaming settles', () => {
    const { container } = render(<MarkdownText text="## Done" />)
    expect(container.querySelector('.chat-stream-cursor')).toBeNull()
    expect(screen.getByRole('heading', { level: 2 })).toHaveTextContent('Done')
  })
})

describe('ChatAnswerCard streaming', () => {
  it('streams an answer as live markdown with a cursor', async () => {
    render(
      <ChatAnswerCard
        calls={[]}
        texts={[['## Live section', '', 'A **strong** claim.', '', TABLE_MARKDOWN].join('\n')]}
        streaming
        busy
        errors={[]}
      />,
    )

    expect(await screen.findByRole('heading', { level: 2 })).toHaveTextContent('Live section')
    expect(screen.getByRole('table')).toBeInTheDocument()
    expect(document.querySelector('.chat-stream-cursor')).not.toBeNull()
  })

  it('settles without a cursor and strips duplicate visual tables', async () => {
    render(
      <ChatAnswerCard
        calls={[]}
        texts={[['Intro.', '', TABLE_MARKDOWN].join('\n')]}
        visuals={[REGION_VISUAL]}
        streaming={false}
        busy={false}
        errors={[]}
      />,
    )

    expect(await screen.findByText('Intro.')).toBeInTheDocument()
    expect(document.querySelector('.chat-stream-cursor')).toBeNull()
    expect(screen.getAllByRole('table')).toHaveLength(1)
    expect(screen.getAllByText('APAC')).toHaveLength(1)
  })
})
