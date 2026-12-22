import { useCallback, useEffect, useRef, useState } from 'react'
import {
  api,
  getErrorMessage,
  isUnauthorized,
  streamProcessingActivity,
} from '../api'
import type { ProcessingRun } from '../types'

export interface ProcessingRuns {
  runs: ProcessingRun[]
  loading: boolean
  error: string | null
  reload: () => void
}

const RECONNECT_BASE_MS = 2_000
const RECONNECT_MAX_MS = 15_000

/**
 * Live processing activity.
 *
 * The list is pushed by the server over SSE; `reload` is the one
 * request-based path, used by the Refresh button and after a mutation that
 * queues work. When the stream drops, it reconnects with capped exponential
 * backoff until the screen unmounts.
 */
export function useProcessingRuns(onUnauthorized: () => void): ProcessingRuns {
  const [runs, setRuns] = useState<ProcessingRun[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const onUnauthorizedRef = useRef(onUnauthorized)
  useEffect(() => {
    onUnauthorizedRef.current = onUnauthorized
  }, [onUnauthorized])

  const manualController = useRef<AbortController | null>(null)

  const reload = useCallback(() => {
    manualController.current?.abort()
    const controller = new AbortController()
    manualController.current = controller
    setLoading(true)
    api
      .listProcessingActivity({ signal: controller.signal })
      .then((activity) => {
        if (controller.signal.aborted) return
        setRuns(activity.items)
        setError(null)
      })
      .catch((caught: unknown) => {
        if (controller.signal.aborted) return
        if (caught instanceof Error && caught.name === 'AbortError') return
        if (isUnauthorized(caught)) {
          onUnauthorizedRef.current()
          return
        }
        setError(getErrorMessage(caught))
      })
      .finally(() => {
        if (controller.signal.aborted) return
        if (manualController.current === controller) manualController.current = null
        setLoading(false)
      })
  }, [])

  useEffect(() => {
    let disposed = false
    let controller: AbortController | null = null
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null
    let attempt = 0
    let hasSnapshot = false

    function scheduleReconnect(): void {
      if (disposed || reconnectTimer !== null) return
      const delay = Math.min(RECONNECT_BASE_MS * 2 ** attempt, RECONNECT_MAX_MS)
      attempt += 1
      reconnectTimer = setTimeout(() => {
        reconnectTimer = null
        void connect()
      }, delay)
    }

    async function connect(): Promise<void> {
      if (disposed) return
      const current = new AbortController()
      controller = current
      try {
        await streamProcessingActivity({
          signal: current.signal,
          onEvent: (event) => {
            if (disposed || current.signal.aborted) return
            if (event.type !== 'snapshot' || !Array.isArray(event.items)) return
            attempt = 0
            hasSnapshot = true
            setRuns(event.items)
            setError(null)
            setLoading(false)
          },
        })
        if (disposed || current.signal.aborted) return
        setLoading(false)
        scheduleReconnect()
      } catch (caught: unknown) {
        if (disposed || current.signal.aborted) return
        if (caught instanceof Error && caught.name === 'AbortError') return
        if (isUnauthorized(caught)) {
          onUnauthorizedRef.current()
          return
        }
        // Avoid flashing a transient disconnect error during a single proxy/dev
        // reload once live data is already loaded; surface it if retry fails too.
        if (!hasSnapshot || attempt > 0) {
          setError(getErrorMessage(caught))
        }
        setLoading(false)
        scheduleReconnect()
      }
    }

    void connect()

    return () => {
      disposed = true
      if (reconnectTimer !== null) clearTimeout(reconnectTimer)
      controller?.abort()
      manualController.current?.abort()
    }
  }, [])

  return { runs, loading, error, reload }
}
