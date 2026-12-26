/**
 * Crisp, self-contained SVG file-type icon system shared by the document graph
 * renderer (cached HiDPI `HTMLImageElement` sprites + Canvas2D fallback) and
 * React UI components (`<FileTypeIcon />`).
 */

export type FileIconKind =
  | 'pdf'
  | 'docx'
  | 'xlsx'
  | 'csv'
  | 'pptx'
  | 'md'
  | 'txt'
  | 'json'
  | 'file'

export interface FileIconThemeSpec {
  readonly label: string
  readonly accent: string
  readonly accentDark: string
  readonly tint: string
}

export const FILE_ICON_SPECS: Record<FileIconKind, FileIconThemeSpec> = {
  pdf: {
    label: 'PDF',
    accent: '#E11D48',
    accentDark: '#BE123C',
    tint: '#FFE4E6',
  },
  docx: {
    label: 'DOC',
    accent: '#2563EB',
    accentDark: '#1D4ED8',
    tint: '#DBEAFE',
  },
  xlsx: {
    label: 'XLS',
    accent: '#059669',
    accentDark: '#047857',
    tint: '#D1FAE5',
  },
  csv: {
    label: 'CSV',
    accent: '#0D9488',
    accentDark: '#0F766E',
    tint: '#CCFBF1',
  },
  pptx: {
    label: 'PPT',
    accent: '#EA580C',
    accentDark: '#C2410C',
    tint: '#FFEDD5',
  },
  md: {
    label: 'MD',
    accent: '#4F46E5',
    accentDark: '#4338CA',
    tint: '#E0E7FF',
  },
  txt: {
    label: 'TXT',
    accent: '#475569',
    accentDark: '#334155',
    tint: '#F1F5F9',
  },
  json: {
    label: 'JSON',
    accent: '#D97706',
    accentDark: '#B45309',
    tint: '#FEF3C7',
  },
  file: {
    label: 'FILE',
    accent: '#64748B',
    accentDark: '#475569',
    tint: '#F1F5F9',
  },
}

const FOLD_EDGE_COLORS: Record<FileIconKind, string> = {
  pdf: '#FECDD3',
  docx: '#BFDBFE',
  xlsx: '#A7F3D0',
  csv: '#99F6E4',
  pptx: '#FED7AA',
  md: '#C7D2FE',
  txt: '#CBD5E1',
  json: '#FDE68A',
  file: '#E2E8F0',
}

/** Case-insensitive, whitespace-trimmed extension lookup. */
export function fileIconKindFor(filename: string): FileIconKind {
  const value = filename.trim().toLowerCase()
  const slash = Math.max(value.lastIndexOf('/'), value.lastIndexOf('\\'))
  const base = slash >= 0 ? value.slice(slash + 1) : value
  const dot = base.lastIndexOf('.')
  const extension = dot >= 0 ? base.slice(dot + 1) : ''

  switch (extension) {
    case 'pdf':
      return 'pdf'
    case 'docx':
    case 'doc':
    case 'rtf':
    case 'odt':
      return 'docx'
    case 'xlsx':
    case 'xls':
    case 'ods':
      return 'xlsx'
    case 'csv':
    case 'tsv':
      return 'csv'
    case 'pptx':
    case 'ppt':
    case 'key':
      return 'pptx'
    case 'md':
    case 'markdown':
      return 'md'
    case 'txt':
    case 'log':
      return 'txt'
    case 'json':
    case 'jsonl':
    case 'yaml':
    case 'yml':
    case 'xml':
      return 'json'
    default:
      return 'file'
  }
}

const PAPER_BODY_PATH =
  'M8.2 2.5H20.2L27 9.3V26.3C27 28.067 25.567 29.5 23.8 29.5H8.2C6.433 29.5 5 28.067 5 26.3V5.7C5 3.933 6.433 2.5 8.2 2.5Z'
const FOLD_FLAP_PATH = 'M20.2 2.5V7.1C20.2 8.315 21.185 9.3 22.4 9.3H27L20.2 2.5Z'
const FOLD_SHADOW_PATH = 'M21.2 9.3H27V11.6L21.2 9.3Z'

function renderUpperArtwork(kind: FileIconKind): string {
  switch (kind) {
    case 'pdf':
      return [
        '<rect x="8.2" y="6.8" width="7.2" height="2.4" rx="1.2" fill="#F43F5E" opacity="0.3"/>',
        '<rect x="8.2" y="10.7" width="13.8" height="1.5" rx="0.75" fill="#CBD5E1"/>',
        '<rect x="8.2" y="13.4" width="10.4" height="1.5" rx="0.75" fill="#E2E8F0"/>',
      ].join('')
    case 'docx':
      return [
        '<rect x="8.2" y="6.8" width="8.6" height="2.3" rx="1.15" fill="#2563EB" opacity="0.28"/>',
        '<rect x="8.2" y="10.7" width="14.2" height="1.5" rx="0.75" fill="#93C5FD"/>',
        '<rect x="8.2" y="13.4" width="11.2" height="1.5" rx="0.75" fill="#CBD5E1"/>',
      ].join('')
    case 'xlsx':
      return [
        '<rect x="8.2" y="9.8" width="15.6" height="2" rx="0.6" fill="#10B981" opacity="0.28"/>',
        '<rect x="8.2" y="9.8" width="15.6" height="5.4" rx="0.9" fill="none" stroke="#34D399" stroke-width="0.9"/>',
        '<path d="M8.2 11.7H23.8M8.2 13.5H23.8M13.4 9.8V15.2M18.6 9.8V15.2" stroke="#6EE7B7" stroke-width="0.7"/>',
      ].join('')
    case 'csv':
      return [
        '<rect x="8.2" y="7" width="4.1" height="1.8" rx="0.9" fill="#0D9488" opacity="0.42"/>',
        '<rect x="13.2" y="7" width="3" height="1.8" rx="0.9" fill="#14B8A6" opacity="0.34"/>',
        '<rect x="17.1" y="7" width="2" height="1.8" rx="0.9" fill="#14B8A6" opacity="0.28"/>',
        '<rect x="8.2" y="10.2" width="3.6" height="1.6" rx="0.8" fill="#CBD5E1"/>',
        '<rect x="12.7" y="10.2" width="5.2" height="1.6" rx="0.8" fill="#99F6E4"/>',
        '<rect x="18.8" y="10.2" width="4.2" height="1.6" rx="0.8" fill="#CBD5E1"/>',
        '<rect x="8.2" y="13.2" width="5" height="1.6" rx="0.8" fill="#CBD5E1"/>',
        '<rect x="14.1" y="13.2" width="2.8" height="1.6" rx="0.8" fill="#CBD5E1"/>',
        '<rect x="17.8" y="13.2" width="4.8" height="1.6" rx="0.8" fill="#99F6E4"/>',
      ].join('')
    case 'pptx':
      return [
        '<path d="M8.5 14.6H23.5" stroke="#FED7AA" stroke-width="0.9" stroke-linecap="round"/>',
        '<rect x="9.6" y="11.4" width="3" height="3.0" rx="0.7" fill="#FDBA74"/>',
        '<rect x="14.5" y="9.8" width="3" height="4.6" rx="0.7" fill="#FB923C"/>',
        '<rect x="19.4" y="10.6" width="3" height="3.8" rx="0.7" fill="#F97316"/>',
        '<rect x="8.2" y="7.0" width="8.6" height="1.6" rx="0.8" fill="#EA580C" opacity="0.28"/>',
      ].join('')
    case 'md':
      return [
        '<rect x="8.2" y="6.9" width="3" height="2.2" rx="0.8" fill="#4F46E5" opacity="0.5"/>',
        '<rect x="12.2" y="7.2" width="6.2" height="1.6" rx="0.8" fill="#818CF8"/>',
        '<circle cx="9.2" cy="11.4" r="0.95" fill="#6366F1" opacity="0.65"/>',
        '<rect x="11.2" y="10.65" width="11.4" height="1.5" rx="0.75" fill="#CBD5E1"/>',
        '<circle cx="9.2" cy="14.1" r="0.95" fill="#6366F1" opacity="0.45"/>',
        '<rect x="11.2" y="13.35" width="8.6" height="1.5" rx="0.75" fill="#E2E8F0"/>',
      ].join('')
    case 'txt':
      return [
        '<rect x="8.2" y="7.1" width="9.4" height="1.7" rx="0.85" fill="#64748B" opacity="0.55"/>',
        '<rect x="8.2" y="10.5" width="14.8" height="1.5" rx="0.75" fill="#94A3B8" opacity="0.7"/>',
        '<rect x="8.2" y="13.3" width="11.4" height="1.5" rx="0.75" fill="#CBD5E1"/>',
      ].join('')
    case 'json':
      return [
        '<path d="M11.6 9.6C10.65 9.6 10.15 10.05 10.15 10.8V11.6C10.15 12.1 9.75 12.4 9.2 12.4C9.75 12.4 10.15 12.7 10.15 13.2V14.0C10.15 14.75 10.65 15.2 11.6 15.2" fill="none" stroke="#D97706" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/>',
        '<path d="M20.4 9.6C21.35 9.6 21.85 10.05 21.85 10.8V11.6C21.85 12.1 22.25 12.4 22.8 12.4C22.25 12.4 21.85 12.7 21.85 13.2V14.0C21.85 14.75 21.35 15.2 20.4 15.2" fill="none" stroke="#D97706" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/>',
        '<rect x="13.1" y="10.85" width="5.8" height="1.25" rx="0.625" fill="#F59E0B" opacity="0.72"/>',
        '<rect x="13.1" y="12.85" width="4.2" height="1.25" rx="0.625" fill="#FCD34D"/>',
      ].join('')
    case 'file':
      return [
        '<rect x="8.4" y="10.8" width="11.2" height="1.8" rx="0.9" fill="#94A3B8"/>',
        '<rect x="8.4" y="14.7" width="15.2" height="1.6" rx="0.8" fill="#CBD5E1"/>',
        '<rect x="8.4" y="18.5" width="13.4" height="1.6" rx="0.8" fill="#CBD5E1"/>',
        '<rect x="8.4" y="22.3" width="9.2" height="1.6" rx="0.8" fill="#E2E8F0"/>',
      ].join('')
  }
}

function renderBadge(kind: FileIconKind, badgeId: string): string {
  if (kind === 'file') {
    return ''
  }

  const spec = FILE_ICON_SPECS[kind]
  const fontSize = kind === 'json' ? '6.2' : kind === 'md' ? '7.8' : '7.4'
  const letterSpacing = kind === 'json' ? '0.25' : kind === 'md' ? '0.55' : '0.45'

  return [
    `<rect x="4" y="17.4" width="24" height="9.6" rx="2.5" fill="${spec.accentDark}" opacity="0.22"/>`,
    `<rect x="3.5" y="16.4" width="25" height="9.8" rx="2.6" fill="url(#${badgeId})"/>`,
    '<rect x="4" y="16.9" width="24" height="8.8" rx="2.1" fill="none" stroke="#FFFFFF" stroke-opacity="0.18" stroke-width="0.6"/>',
    `<text x="16" y="21.5" text-anchor="middle" dominant-baseline="central" font-family="system-ui,-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif" font-size="${fontSize}" font-weight="800" letter-spacing="${letterSpacing}" fill="#FFFFFF">${spec.label}</text>`,
  ].join('')
}

const svgCache = new Map<FileIconKind, string>()
const dataUrlCache = new Map<FileIconKind, string>()

/** Returns the self-contained 32×32 SVG markup for a file icon kind. */
export function getFileIconSvg(kind: FileIconKind): string {
  const cached = svgCache.get(kind)
  if (cached) {
    return cached
  }

  const spec = FILE_ICON_SPECS[kind]
  const paperId = `fi-bg-${kind}`
  const foldId = `fi-fold-${kind}`
  const badgeId = `fi-badge-${kind}`
  const foldEdge = FOLD_EDGE_COLORS[kind]

  const badgeGradient =
    kind === 'file'
      ? ''
      : `<linearGradient id="${badgeId}" x1="16" y1="16.4" x2="16" y2="26.2" gradientUnits="userSpaceOnUse"><stop offset="0%" stop-color="${spec.accent}"/><stop offset="100%" stop-color="${spec.accentDark}"/></linearGradient>`

  const svg = [
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32" width="32" height="32" fill="none">',
    '<defs>',
    `<linearGradient id="${paperId}" x1="16" y1="2.5" x2="16" y2="29.5" gradientUnits="userSpaceOnUse"><stop offset="0%" stop-color="#FFFFFF"/><stop offset="100%" stop-color="#F1F5F9"/></linearGradient>`,
    `<linearGradient id="${foldId}" x1="20.2" y1="2.5" x2="27" y2="9.3" gradientUnits="userSpaceOnUse"><stop offset="0%" stop-color="${spec.tint}"/><stop offset="100%" stop-color="${foldEdge}"/></linearGradient>`,
    badgeGradient,
    '</defs>',
    `<path d="${PAPER_BODY_PATH}" fill="url(#${paperId})" stroke="#CBD5E1" stroke-width="0.9" stroke-linejoin="round"/>`,
    renderUpperArtwork(kind),
    `<path d="${FOLD_SHADOW_PATH}" fill="#0F172A" opacity="0.08"/>`,
    `<path d="${FOLD_FLAP_PATH}" fill="url(#${foldId})" stroke="#CBD5E1" stroke-width="0.75" stroke-linejoin="round"/>`,
    renderBadge(kind, badgeId),
    '</svg>',
  ].join('')

  svgCache.set(kind, svg)
  return svg
}

/** Returns a cached UTF-8 SVG data URL suitable for `<img>` and Canvas sprites. */
export function getFileIconDataUrl(kind: FileIconKind): string {
  const cached = dataUrlCache.get(kind)
  if (cached) {
    return cached
  }
  const url = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(getFileIconSvg(kind))}`
  dataUrlCache.set(kind, url)
  return url
}

interface SpriteCacheEntry {
  img: HTMLImageElement
  loaded: boolean
  failed: boolean
  waiters: Set<() => void>
}

const spriteCache = new Map<FileIconKind, SpriteCacheEntry>()

/**
 * Returns a decoded `HTMLImageElement` sprite for canvas rendering, or `null`
 * while loading (or when `Image` is unavailable / fails to load). Pass `onLoad`
 * to trigger a repaint once the sprite finishes decoding.
 */
export function getFileIconSprite(
  kind: FileIconKind,
  onLoad?: () => void,
): HTMLImageElement | null {
  if (typeof Image === 'undefined') {
    return null
  }

  let entry = spriteCache.get(kind)
  if (!entry) {
    const img = new Image()
    const created: SpriteCacheEntry = {
      img,
      loaded: false,
      failed: false,
      waiters: new Set(),
    }
    entry = created
    spriteCache.set(kind, created)

    if (onLoad) {
      created.waiters.add(onLoad)
    }

    img.decoding = 'async'
    img.onload = () => {
      created.loaded = true
      const callbacks = Array.from(created.waiters)
      created.waiters.clear()
      for (const callback of callbacks) {
        callback()
      }
    }
    img.onerror = () => {
      created.failed = true
      created.waiters.clear()
    }
    img.src = getFileIconDataUrl(kind)
  }

  if (entry.loaded && entry.img.naturalWidth > 0) {
    return entry.img
  }

  if (!entry.failed && onLoad) {
    entry.waiters.add(onLoad)
  }

  return null
}

/**
 * Draws a crisp multi-color folded-paper fallback icon using only standard
 * Canvas2D path primitives (no `roundRect`), used before sprites decode or in
 * environments without `Image.onload`.
 */
export function drawFallbackFileIcon(
  ctx: CanvasRenderingContext2D,
  kind: FileIconKind,
  cx: number,
  cy: number,
  size: number,
): void {
  const spec = FILE_ICON_SPECS[kind]
  const docW = size * 0.68
  const docH = size * 0.84
  const left = cx - docW * 0.5
  const top = cy - docH * 0.5
  const right = left + docW
  const bottom = top + docH
  const fold = docW * 0.31

  ctx.save()

  // Paper body silhouette.
  ctx.beginPath()
  ctx.moveTo(left, top)
  ctx.lineTo(right - fold, top)
  ctx.lineTo(right, top + fold)
  ctx.lineTo(right, bottom)
  ctx.lineTo(left, bottom)
  ctx.closePath()
  ctx.fillStyle = '#FFFFFF'
  ctx.fill()
  ctx.strokeStyle = '#CBD5E1'
  ctx.lineWidth = Math.max(0.75, size * 0.035)
  ctx.stroke()

  // Dog-ear corner fold.
  ctx.beginPath()
  ctx.moveTo(right - fold, top)
  ctx.lineTo(right - fold, top + fold)
  ctx.lineTo(right, top + fold)
  ctx.closePath()
  ctx.fillStyle = spec.tint
  ctx.fill()
  ctx.strokeStyle = '#CBD5E1'
  ctx.stroke()

  // Minimal content bar above the ribbon.
  const barX = left + docW * 0.16
  const barH = Math.max(1, docH * 0.06)
  ctx.fillStyle = '#CBD5E1'
  ctx.fillRect(barX, top + docH * 0.34, docW * 0.44, barH)
  ctx.fillRect(barX, top + docH * 0.46, docW * 0.64, barH)

  // Accent ribbon band.
  if (kind !== 'file') {
    const bandPad = size * 0.05
    const bandX = left - bandPad
    const bandW = docW + bandPad * 2
    const bandH = docH * 0.3
    const bandY = top + docH * 0.57
    ctx.beginPath()
    ctx.moveTo(bandX, bandY)
    ctx.lineTo(bandX + bandW, bandY)
    ctx.lineTo(bandX + bandW, bandY + bandH)
    ctx.lineTo(bandX, bandY + bandH)
    ctx.closePath()
    ctx.fillStyle = spec.accent
    ctx.fill()
  } else {
    ctx.fillStyle = '#E2E8F0'
    ctx.fillRect(barX, top + docH * 0.58, docW * 0.56, barH)
    ctx.fillRect(barX, top + docH * 0.7, docW * 0.4, barH)
  }

  ctx.restore()
}
