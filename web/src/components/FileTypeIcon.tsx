import { fileIconKindFor, getFileIconDataUrl, type FileIconKind } from '../lib/fileTypeIcons'

export interface FileTypeIconProps {
  filename?: string
  kind?: FileIconKind
  size?: number
  className?: string
}

export function FileTypeIcon({ filename = '', kind, size = 20, className }: FileTypeIconProps) {
  const resolvedKind = kind ?? fileIconKindFor(filename)

  return (
    <img
      src={getFileIconDataUrl(resolvedKind)}
      alt=""
      aria-hidden="true"
      width={size}
      height={size}
      draggable={false}
      className={className ? `shrink-0 select-none ${className}` : 'shrink-0 select-none'}
    />
  )
}
