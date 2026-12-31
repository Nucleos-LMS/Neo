import { useEffect, useState } from 'react'
import { getPaneBadge, type PaneBadge } from '../lib/api'

/** Poll cadence for the header Browser button. Light: the endpoint is an
 *  in-memory read. Faster while something is happening, so "needs you"
 *  shows within seconds of a pilot stopping. */
export const PANE_BADGE_ACTIVE_MS = 4_000
export const PANE_BADGE_IDLE_MS = 12_000

/**
 * The server's word on whether this thread has a browser session, and who
 * has it (Avery: "it shouldn't need the model to emit a
 * card to access the browser pane — button in header"). Polls while the page
 * is visible; re-checks the moment it becomes visible again (an iPad coming
 * back from another app is exactly when a stopped pilot needs to show).
 */
export function usePaneBadge(task: number): PaneBadge | null {
  const [badge, setBadge] = useState<PaneBadge | null>(null)
  useEffect(() => {
    if (!Number.isFinite(task) || task <= 0) return
    let alive = true
    let timer: ReturnType<typeof setTimeout> | undefined
    let ctl: AbortController | null = null
    let last: PaneBadge | null = null
    const schedule = () => {
      if (!alive) return
      clearTimeout(timer)
      const busy = last?.session && (last.state === 'neo' || last.state === 'needs_you')
      timer = setTimeout(tick, busy ? PANE_BADGE_ACTIVE_MS : PANE_BADGE_IDLE_MS)
    }
    const tick = async () => {
      if (!alive) return
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        schedule()
        return
      }
      ctl?.abort()
      ctl = new AbortController()
      try {
        const b = await getPaneBadge(task, ctl.signal)
        if (!alive) return
        last = b && typeof b === 'object' ? b : null
        setBadge(last)
      } catch {
        /* keep the last answer; a blip must not hide the button */
      }
      schedule()
    }
    const onVisible = () => {
      if (document.visibilityState === 'visible') void tick()
    }
    setBadge(null)
    void tick()
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      alive = false
      clearTimeout(timer)
      ctl?.abort()
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [task])
  return badge
}
