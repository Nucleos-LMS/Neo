import { useCallback, useEffect, useState } from 'react'
import clsx from 'clsx'

import { loadDevices, type DeviceShare } from './DevicePermissions'

/** Who else may use this device, and a way to take it back.
 *
 *  Shares are granted by the owner tapping a share card in a thread
 *  (neo/core/cards/share.md). Previously, there was nowhere in the app to
 *  SEE those grants or undo one: Settings > Devices had only Unpair. The
 *  backend already listed them (GET /api/devices → shares, owned rows only)
 *  and revoked them (POST /api/devices/{id}/revoke); this is the missing UI.
 *  Owner-only by construction: non-owned rows carry no `shares`, and the
 *  revoke route refuses anyone but the owner. */
export function DeviceShares({ label }: { label: string }) {
  const [deviceId, setDeviceId] = useState<string | null>(null)
  const [shares, setShares] = useState<DeviceShare[] | null>(null)
  const [confirming, setConfirming] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const refresh = useCallback(
    async (force = false) => {
      const d = await loadDevices(force)
      const row = (d.devices || []).find(x => x.label === label && x.owned)
      setDeviceId(row?.device_id ?? null)
      setShares(row && Array.isArray(row.shares) ? row.shares : null)
    },
    [label],
  )

  useEffect(() => {
    void refresh()
  }, [refresh])

  if (!deviceId || shares === null) return null

  const revoke = async (email: string) => {
    if (confirming !== email) {
      setConfirming(email)
      return
    }
    setConfirming(null)
    setBusy(email)
    setError(null)
    try {
      const r = await fetch(`/api/devices/${encodeURIComponent(deviceId)}/revoke`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email }),
      })
      const d = (await r.json().catch(() => ({}))) as { shares?: DeviceShare[]; error?: string }
      if (!r.ok || !Array.isArray(d.shares)) {
        setError(d.error === 'owner_only' ? 'Only the owner can revoke a share.' : d.error || `HTTP ${r.status}`)
      } else {
        setShares(d.shares)
      }
      void loadDevices(true)
    } catch (e) {
      setError(String(e))
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="mt-2 rounded-md border border-line px-3 py-2" data-testid={`device-shares-${label}`}>
      <p className="text-[12px] font-medium text-ink-soft">Shared with</p>
      {shares.length === 0 ? (
        <p className="mt-1 text-[11px] text-ink-muted">
          Nobody. Only you can use this device.
        </p>
      ) : (
        <ul className="mt-1 divide-y divide-line">
          {shares.map(s => (
            <li key={s.email} className="flex items-center justify-between gap-3 py-1.5">
              <div className="min-w-0">
                <span className="block truncate text-[13px] text-ink">{s.email}</span>
                {s.created_at ? (
                  <p className="text-[11px] text-ink-muted">
                    since {new Date(s.created_at * 1000).toISOString().slice(0, 10)}
                  </p>
                ) : null}
              </div>
              <button
                type="button"
                aria-label={`Revoke ${s.email}'s access to ${label}`}
                disabled={busy === s.email}
                onClick={() => void revoke(s.email)}
                onBlur={() => setConfirming(c => (c === s.email ? null : c))}
                className={clsx(
                  'shrink-0 rounded-pill border px-3 py-1 text-[12px] font-medium transition-colors',
                  confirming === s.email
                    ? 'border-red bg-red text-on-red'
                    : 'border-line text-ink-soft hover:border-ink hover:text-ink',
                  busy === s.email && 'cursor-not-allowed opacity-50',
                )}
              >
                {busy === s.email ? 'Revoking…' : confirming === s.email ? 'Confirm revoke' : 'Revoke'}
              </button>
            </li>
          ))}
        </ul>
      )}
      {error && <p className="mt-1 text-[11px] text-red">{error}</p>}
    </div>
  )
}
