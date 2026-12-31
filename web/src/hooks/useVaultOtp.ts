import { useEffect, useState } from 'react'
import { ApiError, fetchVaultOtp } from '../lib/api'

export type VaultOtpState = {
  code: string | null
  period: number
  left: number
  error: string | null
  /** The server refused this viewer (404: not their entry, or gone). */
  denied: boolean
}

/** The live authenticator code for one vault entry: fetched from the server
 *  (which holds the seed — it never reaches this browser), refetched the
 *  moment it rolls, with a 1s countdown in between. Shared by the vault
 *  card's readout and the in-thread OTP card. Stops when the caller
 *  unmounts, so nothing keeps ticking off-screen. `entryId` empty = idle. */
export function useVaultOtp(entryId: string): VaultOtpState {
  const [code, setCode] = useState<string | null>(null)
  const [period, setPeriod] = useState(30)
  const [left, setLeft] = useState(0)
  const [error, setError] = useState<string | null>(null)
  const [denied, setDenied] = useState(false)

  useEffect(() => {
    if (!entryId) return
    let alive = true
    let rollTimer: number | undefined
    const fetchCode = async () => {
      try {
        const r = await fetchVaultOtp(entryId)
        if (!alive) return
        setCode(r.code)
        setPeriod(r.period)
        setLeft(r.expires_in)
        setError(null)
        setDenied(false)
        // Refetch right as this code expires (+250ms so the server is
        // already inside the next window).
        rollTimer = window.setTimeout(fetchCode, Math.max(1, r.expires_in) * 1000 + 250)
      } catch (e) {
        if (!alive) return
        setDenied(e instanceof ApiError && e.status === 404)
        setError(e instanceof Error ? e.message : 'Could not fetch the code')
      }
    }
    fetchCode()
    const countdown = window.setInterval(
      () => setLeft(s => (s > 0 ? s - 1 : 0)),
      1000,
    )
    return () => {
      alive = false
      if (rollTimer !== undefined) window.clearTimeout(rollTimer)
      window.clearInterval(countdown)
    }
  }, [entryId])

  return { code, period, left, error, denied }
}
