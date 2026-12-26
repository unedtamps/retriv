import { cleanup, render } from '@testing-library/react'
import { createElement } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { FileTypeIcon } from '../components/FileTypeIcon'
import {
  FILE_ICON_SPECS,
  drawFallbackFileIcon,
  fileIconKindFor,
  getFileIconDataUrl,
  getFileIconSprite,
  getFileIconSvg,
  type FileIconKind,
} from './fileTypeIcons'

const ALL_KINDS: FileIconKind[] = [
  'pdf',
  'docx',
  'xlsx',
  'csv',
  'pptx',
  'md',
  'txt',
  'json',
  'file',
]

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('fileIconKindFor', () => {
  it('maps every supported extension family case-insensitively and trims whitespace', () => {
    const cases: Array<[string, FileIconKind]> = [
      ['report.pdf', 'pdf'],
      ['  ANNUAL_REPORT.PDF  ', 'pdf'],
      ['proposal.docx', 'docx'],
      ['notes.doc', 'docx'],
      ['letter.rtf', 'docx'],
      ['memo.odt', 'docx'],
      ['budget.xlsx', 'xlsx'],
      ['legacy.xls', 'xlsx'],
      ['sheet.ods', 'xlsx'],
      ['export.csv', 'csv'],
      ['metrics.tsv', 'csv'],
      ['deck.pptx', 'pptx'],
      ['slides.ppt', 'pptx'],
      ['keynote.key', 'pptx'],
      ['README.md', 'md'],
      ['guide.markdown', 'md'],
      ['notes.txt', 'txt'],
      ['server.log', 'txt'],
      ['config.json', 'json'],
      ['events.jsonl', 'json'],
      ['workflow.yaml', 'json'],
      ['docker.yml', 'json'],
      ['schema.xml', 'json'],
      ['archive.zip', 'file'],
      ['photo.PNG', 'file'],
      ['Makefile', 'file'],
      ['dir.v1/README', 'file'],
      ['', 'file'],
    ]

    for (const [filename, expected] of cases) {
      expect(fileIconKindFor(filename), filename).toBe(expected)
    }
  })
})

describe('SVG icon output', () => {
  it('produces valid, self-contained SVG with unique IDs and data URLs for every kind', () => {
    const seenIds = new Set<string>()

    for (const kind of ALL_KINDS) {
      const spec = FILE_ICON_SPECS[kind]
      expect(spec.label.length).toBeGreaterThan(0)
      expect(spec.accent).toMatch(/^#[0-9A-Fa-f]{6}$/)
      expect(spec.accentDark).toMatch(/^#[0-9A-Fa-f]{6}$/)
      expect(spec.tint).toMatch(/^#[0-9A-Fa-f]{6}$/)

      const svg = getFileIconSvg(kind)
      expect(svg).toContain('xmlns="http://www.w3.org/2000/svg"')
      expect(svg).toContain('viewBox="0 0 32 32"')
      expect(svg).not.toContain('<foreignObject')
      expect(svg.replace('xmlns="http://www.w3.org/2000/svg"', '')).not.toMatch(/https?:\/\//)

      const ids = Array.from(svg.matchAll(/\bid="([^"]+)"/g), (match) => match[1])
      expect(ids.length).toBeGreaterThanOrEqual(2)
      for (const id of ids) {
        expect(seenIds.has(id), `duplicate id ${id}`).toBe(false)
        seenIds.add(id)
      }

      const dataUrl = getFileIconDataUrl(kind)
      expect(dataUrl.startsWith('data:image/svg+xml;charset=utf-8,')).toBe(true)
      expect(dataUrl.length).toBeGreaterThan('data:image/svg+xml;charset=utf-8,'.length + 100)
    }
  })
})

describe('getFileIconSprite', () => {
  it('caches images, invokes waiters on load, and returns the decoded sprite', () => {
    const instances: Array<{
      decoding: string
      src: string
      naturalWidth: number
      onload: (() => void) | null
      onerror: (() => void) | null
    }> = []

    class FakeImage {
      decoding = ''
      src = ''
      naturalWidth = 0
      onload: (() => void) | null = null
      onerror: (() => void) | null = null
      constructor() {
        instances.push(this)
      }
    }

    vi.stubGlobal('Image', FakeImage)

    const onLoadA = vi.fn()
    const onLoadB = vi.fn()

    expect(getFileIconSprite('pdf', onLoadA)).toBeNull()
    expect(getFileIconSprite('pdf', onLoadB)).toBeNull()
    expect(instances).toHaveLength(1)
    expect(instances[0].decoding).toBe('async')
    expect(instances[0].src).toBe(getFileIconDataUrl('pdf'))

    instances[0].naturalWidth = 32
    instances[0].onload?.()

    expect(onLoadA).toHaveBeenCalledTimes(1)
    expect(onLoadB).toHaveBeenCalledTimes(1)
    expect(getFileIconSprite('pdf')).toBe(instances[0])
  })

  it('clears waiters and stays null when sprite loading fails', () => {
    const instances: Array<{
      onload: (() => void) | null
      onerror: (() => void) | null
      naturalWidth: number
      src: string
      decoding: string
    }> = []

    class FakeImage {
      decoding = ''
      src = ''
      naturalWidth = 0
      onload: (() => void) | null = null
      onerror: (() => void) | null = null
      constructor() {
        instances.push(this)
      }
    }

    vi.stubGlobal('Image', FakeImage)

    const onLoad = vi.fn()
    expect(getFileIconSprite('csv', onLoad)).toBeNull()
    instances[0].onerror?.()

    expect(onLoad).not.toHaveBeenCalled()
    expect(getFileIconSprite('csv', onLoad)).toBeNull()
    expect(instances).toHaveLength(1)
  })
})

describe('drawFallbackFileIcon', () => {
  it('draws cleanly using minimal Canvas2D primitives without roundRect', () => {
    const ctx = {
      fillStyle: '',
      strokeStyle: '',
      lineWidth: 0,
      save: vi.fn(),
      restore: vi.fn(),
      beginPath: vi.fn(),
      moveTo: vi.fn(),
      lineTo: vi.fn(),
      closePath: vi.fn(),
      fill: vi.fn(),
      stroke: vi.fn(),
      fillRect: vi.fn(),
    } as unknown as CanvasRenderingContext2D

    for (const kind of ALL_KINDS) {
      drawFallbackFileIcon(ctx, kind, 100, 120, 28)
    }

    expect(ctx.save).toHaveBeenCalledTimes(ALL_KINDS.length)
    expect(ctx.restore).toHaveBeenCalledTimes(ALL_KINDS.length)
    expect(ctx.lineTo).toHaveBeenCalled()
    expect(ctx.fill).toHaveBeenCalled()
    expect(ctx.stroke).toHaveBeenCalled()
  })
})

describe('FileTypeIcon', () => {
  it('renders an img with SVG data URL and explicit dimensions', () => {
    const { container } = render(createElement(FileTypeIcon, { filename: 'report.pdf', size: 24 }))
    const img = container.querySelector('img')
    expect(img).not.toBeNull()
    expect(img?.getAttribute('src')).toBe(getFileIconDataUrl('pdf'))
    expect(img?.getAttribute('src')).toContain('data:image/svg+xml')
    expect(img?.getAttribute('width')).toBe('24')
    expect(img?.getAttribute('height')).toBe('24')
    expect(img?.getAttribute('aria-hidden')).toBe('true')
    expect(img?.getAttribute('alt')).toBe('')
  })

  it('defaults size to 20 and honors explicit kind overrides', () => {
    const { container } = render(
      createElement(FileTypeIcon, { kind: 'xlsx', className: 'opacity-90' }),
    )
    const img = container.querySelector('img')
    expect(img).not.toBeNull()
    expect(img?.getAttribute('src')).toBe(getFileIconDataUrl('xlsx'))
    expect(img?.getAttribute('width')).toBe('20')
    expect(img?.getAttribute('height')).toBe('20')
    expect(img?.className).toContain('shrink-0')
    expect(img?.className).toContain('select-none')
    expect(img?.className).toContain('opacity-90')
  })
})
