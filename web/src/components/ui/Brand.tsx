export function BrandMark({
  size = 28,
  inverted = false,
}: {
  size?: number
  inverted?: boolean
}) {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 64 64"
      width={size}
      height={size}
      className="shrink-0"
    >
      <rect
        x="1"
        y="1"
        width="62"
        height="62"
        rx="14"
        fill="#141615"
        stroke={inverted ? '#3B423F' : '#282D2B'}
        strokeWidth="2"
      />
      <path fill="#F7F9F8" d="M13 13H47.5L40 20.5H20.5V40L13 47.5Z" />
      <path fill="#F7F9F8" d="M51 51H16.5L24 43.5H43.5V24L51 16.5Z" />
      <rect x="25" y="25" width="14" height="14" fill="#10B981" />
    </svg>
  )
}

export function BrandLockup({ inverted = false }: { inverted?: boolean }) {
  return (
    <div className="flex items-center gap-2.5">
      <BrandMark inverted={inverted} />
      <p
        className={`text-[0.9375rem] font-semibold tracking-[-0.02em] ${
          inverted ? 'text-white' : 'text-ink'
        }`}
      >
        Retriv
      </p>
    </div>
  )
}
