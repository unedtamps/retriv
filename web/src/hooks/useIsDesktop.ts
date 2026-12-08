import { useEffect, useState } from 'react'

const WIDE_SCREEN = '(min-width: 1024px)'

export function useIsDesktop(): boolean {
  const [isDesktop, setIsDesktop] = useState(() => currentMatch()?.matches ?? false)

  useEffect(() => {
    const media = currentMatch()
    if (media === null) return
    const update = () => setIsDesktop(media.matches)
    update()
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [])

  return isDesktop
}

function currentMatch(): MediaQueryList | null {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return null
  return window.matchMedia(WIDE_SCREEN)
}
