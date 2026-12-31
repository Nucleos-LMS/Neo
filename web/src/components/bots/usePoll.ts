import { useEffect, useRef, useState } from 'react'
import { BotsApiError } from '../../pages/bots/api'

/* Poll a JSON getter every `ms` while the page is visible. A 404/405 means
 * the backend does not have this route yet (a Phase 1 server): `missing`
 * turns true and polling stops, so the caller can hide the feature. Other
 * errors keep the last good value and keep trying. */
export function usePoll<T>(
  key: string,
  fetcher: (signal: AbortSignal) => Promise<T>,
  ms: number,
): { value: T | null; missing: boolean; error: string | null } {
  const [value, setValue] = useState<T | null>(null)
  const [missing, setMissing] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const fetchRef = useRef(fetcher)
  fetchRef.current = fetcher

  useEffect(() => {
    let alive = true
    let timer: ReturnType<typeof setTimeout> | undefined
    let ac: AbortController | null = null
    setValue(null)
    setMissing(false)
    setError(null)
    const visible = () => typeof document === 'undefined' || document.visibilityState !== 'hidden'
    const schedule = () => {
      if (timer) clearTimeout(timer)
      timer = setTimeout(tick, ms)
    }
    const tick = async () => {
      if (!alive) return
      if (!visible()) return // resumes on visibilitychange
      ac?.abort()
      ac = new AbortController()
      try {
        const v = await fetchRef.current(ac.signal)
        if (!alive) return
        setValue(v)
        setError(null)
      } catch (e) {
        if (!alive || (e as { name?: string }).name === 'AbortError') return
        if (e instanceof BotsApiError && (e.status === 404 || e.status === 405)) {
          setMissing(true)
          return // no route: stop
        }
        setError(e instanceof Error ? e.message : 'Could not refresh.')
      }
      if (alive) schedule()
    }
    const onVis = () => { if (visible()) { if (timer) clearTimeout(timer); tick() } }
    document.addEventListener('visibilitychange', onVis)
    tick()
    return () => {
      alive = false
      ac?.abort()
      if (timer) clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVis)
    }
  }, [key, ms])

  return { value, missing, error }
}
