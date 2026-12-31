import { useCallback, useEffect, useState } from 'react'
import clsx from 'clsx'

/** Per-device permissions: what Neo may do on this machine.
 *  The OWNER turns each on/off; Terminal and Administrator start OFF. */
type Perm = { key: string; label: string; help: string; owner_only: boolean; requires?: string | null }

export type DeviceShare = { email: string; shared_by?: string | null; created_at?: number | null }
type Row = {
  device_id: string
  label: string
  owned: boolean
  permissions?: Record<string, boolean>
  shares?: DeviceShare[]
}

let cache: Promise<{ devices: Row[]; permission_catalog: Perm[] }> | null = null
/** One GET /api/devices shared by every per-device panel in Settings. */
export function loadDevices(force = false) {
  if (!cache || force) {
    cache = fetch('/api/devices')
      .then(r => r.json())
      .catch(() => ({ devices: [], permission_catalog: [] }))
  }
  return cache
}

export function DevicePermissions({ label }: { label: string }) {
  const [row, setRow] = useState<Row | null>(null)
  const [catalog, setCatalog] = useState<Perm[]>([])
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const refresh = useCallback(async (force = false) => {
    const d = await loadDevices(force)
    setCatalog(d.permission_catalog || [])
    setRow((d.devices || []).find(x => x.label === label && x.owned) || null)
  }, [label])

  useEffect(() => {
    void refresh()
  }, [refresh])

  if (!row || !row.permissions || !catalog.length) return null
  const perms = row.permissions

  const toggle = async (key: string) => {
    const enabled = !perms[key]
    if (enabled && (key === 'terminal' || key === 'admin')) {
      const ok = window.confirm(
        key === 'terminal'
          ? `Let Neo run commands on "${label}" as you? Every command is logged with who asked and its output. You can pause it from the Neo tray menu on that machine.`
          : `Let Neo's commands on "${label}" use sudo (administrator)? The machine may still require a password.`,
      )
      if (!ok) return
    }
    setBusy(key)
    setError(null)
    try {
      const r = await fetch(`/api/devices/${encodeURIComponent(row.device_id)}/permissions`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ permission: key, enabled }),
      })
      const d = (await r.json().catch(() => ({}))) as { permissions?: Record<string, boolean>; error?: string }
      if (!r.ok || !d.permissions) setError(d.error || `HTTP ${r.status}`)
      else setRow({ ...row, permissions: d.permissions })
      void loadDevices(true)
    } catch (e) {
      setError(String(e))
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="mt-2 rounded-md border border-line px-3 py-2">
      <p className="text-[12px] font-medium text-ink-soft">What Neo can do on this device</p>
      <ul className="mt-1 divide-y divide-line">
        {catalog.map(p => {
          const on = !!perms[p.key]
          const blocked = !!p.requires && !perms[p.requires] && !on
          return (
            <li key={p.key} className="flex items-center justify-between gap-3 py-1.5">
              <div className="min-w-0">
                <span className="text-[13px] text-ink">{p.label}</span>
                <p className="text-[11px] text-ink-muted">{p.help}</p>
              </div>
              <button
                type="button"
                role="switch"
                aria-checked={on}
                aria-label={`${p.label} on ${label}`}
                disabled={busy === p.key || blocked}
                title={blocked ? `Turn on ${p.requires} first` : undefined}
                onClick={() => void toggle(p.key)}
                className={clsx(
                  'relative inline-flex h-5 w-9 shrink-0 items-center rounded-full transition-colors',
                  on ? 'bg-echo' : 'bg-line',
                  (busy === p.key || blocked) && 'opacity-50',
                )}
              >
                <span
                  className={clsx(
                    'inline-block h-3.5 w-3.5 transform rounded-full bg-white shadow transition-transform',
                    on ? 'translate-x-[18px]' : 'translate-x-1',
                  )}
                />
              </button>
            </li>
          )
        })}
      </ul>
      {error && <p className="mt-1 text-[11px] text-red">{error}</p>}
    </div>
  )
}
