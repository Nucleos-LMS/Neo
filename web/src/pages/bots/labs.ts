import { useEffect, useState } from 'react'
import { getLabs } from './api'

/* Is the Bots Labs feature on for this user? FAIL CLOSED: anything but the
 * literal `true` means hidden.
 *
 * But only a REAL answer is remembered. A network error or a non-2xx (a 502
 * while Neo restarts for a promotion) is "don't know yet", not "off": it is
 * retried a few times with backoff, never cached, and the nav asks again when
 * the app comes back to the foreground. Previously, one 502 during a
 * restart was cached as "off" for the whole page load, and the Bots tab
 * vanished from an installed phone app until it was force-reloaded. */

const RETRY_DELAYS_MS = [1000, 2000, 4000, 8000]

let cached: Promise<boolean> | null = null

function sleep(ms: number): Promise<void> {
  return new Promise(r => setTimeout(r, ms))
}

async function ask(): Promise<boolean> {
  for (let i = 0; ; i++) {
    try {
      const r = await getLabs()
      return r?.labs_bots === true
    } catch (err) {
      if ((err as { name?: string } | null)?.name === 'AbortError') throw err
      if (i >= RETRY_DELAYS_MS.length) throw err
      await sleep(RETRY_DELAYS_MS[i])
    }
  }
}

export function labsBotsEnabled(): Promise<boolean> {
  if (!cached) {
    const p: Promise<boolean> = ask().catch(() => {
      // Unknown, not "off": drop it so the next caller asks again.
      if (cached === p) cached = null
      return false
    })
    cached = p
  }
  return cached
}

/** Tests only: forget the cached answer. */
export function resetLabsCache(): void {
  cached = null
}

export function useLabsBots(): boolean {
  const [on, setOn] = useState(false)
  useEffect(() => {
    let alive = true
    let known = false
    const check = () => {
      if (known) return
      labsBotsEnabled().then(v => { if (alive && v) { known = true; setOn(true) } })
    }
    check()
    // An installed phone app stays loaded for days: re-ask on return to the
    // foreground so a failed first answer heals without a reload.
    const onVisible = () => { if (document.visibilityState === 'visible') check() }
    document.addEventListener('visibilitychange', onVisible)
    window.addEventListener('focus', check)
    return () => {
      alive = false
      document.removeEventListener('visibilitychange', onVisible)
      window.removeEventListener('focus', check)
    }
  }, [])
  return on
}
