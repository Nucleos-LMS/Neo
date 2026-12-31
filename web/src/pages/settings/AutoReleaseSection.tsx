import { useCallback, useEffect, useState } from 'react'
import {
  getNeoAutoRelease, putNeoAutoRelease,
  type NeoAutoRelease, type NeoReleaseCadence, type NeoReleaseSoak,
} from '../../lib/api'
import { fmtWhenRel } from './updateStatus'

/**
 * Settings > Releases > Schedule: cut a release on a
 * cadence. Each scheduled slot builds a beta from the running commit (only if
 * beta doesn't already have it); once it has soaked on beta it is published
 * to stable. Every gate the buttons run still runs. Server:
 * neo/release/auto_release.py via /api/neo/releases/auto.
 */

const CADENCES: { v: NeoReleaseCadence; label: string }[] = [
  { v: 'off', label: 'Off' },
  { v: 'daily', label: 'Daily' },
  { v: 'weekly', label: 'Weekly (Mondays)' },
  { v: 'monthly', label: 'Monthly (the 1st)' },
  { v: 'quarterly', label: 'Quarterly (Jan, Apr, Jul, Oct 1st)' },
]
const SOAKS: { v: NeoReleaseSoak; label: string }[] = [
  { v: '0', label: 'Straight to stable' },
  { v: '4', label: '4 hours on beta' },
  { v: '24', label: '1 day on beta' },
  { v: '72', label: '3 days on beta' },
  { v: 'beta_only', label: 'Beta only (I publish stable)' },
]

export function hourLabel(h: number): string {
  const ampm = h < 12 ? 'AM' : 'PM'
  const h12 = h % 12 === 0 ? 12 : h % 12
  return `${h12}:00 ${ampm}`
}

/** "Mon, 10:00 AM PST" in the schedule's own zone. */
export function fmtSlot(iso: string | null, tz: string): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (isNaN(d.getTime())) return iso
  return d.toLocaleString('en-US', {
    timeZone: tz, weekday: 'short', month: 'short', day: 'numeric',
    hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
  })
}

export function AutoReleaseSection({ ready, className }: { ready: boolean; className: string }) {
  const [s, setS] = useState<NeoAutoRelease | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      setS((await getNeoAutoRelease(signal)).schedule)
    } catch (e) {
      if ((e as { name?: string }).name !== 'AbortError') setErr(String((e as Error).message || e))
    }
  }, [])
  useEffect(() => {
    const ac = new AbortController()
    void load(ac.signal)
    return () => ac.abort()
  }, [load])

  const save = async (patch: { cadence?: NeoReleaseCadence; hour?: number; soak_hours?: NeoReleaseSoak }) => {
    if (!s) return
    setBusy(true)
    setErr(null)
    try {
      const tz = Intl.DateTimeFormat().resolvedOptions().timeZone
      const r = await putNeoAutoRelease({
        cadence: patch.cadence ?? s.cadence,
        hour: patch.hour ?? s.hour,
        soak_hours: patch.soak_hours ?? (s.soak as NeoReleaseSoak),
        // Turning it on pins the schedule to the zone of whoever set it.
        ...(s.cadence === 'off' && patch.cadence && patch.cadence !== 'off' && tz ? { tz } : {}),
      })
      setS(r.schedule)
    } catch (e) {
      setErr(String((e as Error).message || e))
    } finally {
      setBusy(false)
    }
  }

  if (!s) return null
  const on = s.cadence !== 'off'
  const disabled = busy || (!ready && !on)
  return (
    <section className={className} aria-label="Release schedule">
      <h3 className="text-[15px] font-medium text-ink">Schedule</h3>
      <p className="mt-1 text-[13px] text-ink-muted">
        Release automatically: each scheduled time builds a beta from the commit this Neo is running
        (skipped when beta already has it), then publishes it to stable after it has soaked on beta.
        The leak gate and signing still run on every build.
      </p>
      <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-2 text-[13px] text-ink">
        <label className="flex items-center gap-2">
          <span>Release</span>
          <select aria-label="Release cadence" value={s.cadence} disabled={disabled}
            onChange={e => void save({ cadence: e.target.value as NeoReleaseCadence })}
            className="rounded border border-line bg-paper px-2 py-1">
            {CADENCES.map(c => <option key={c.v} value={c.v}>{c.label}</option>)}
          </select>
        </label>
        {on && (
          <>
            <label className="flex items-center gap-2">
              <span>at</span>
              <select aria-label="Release hour" value={s.hour} disabled={busy}
                onChange={e => void save({ hour: Number(e.target.value) })}
                className="rounded border border-line bg-paper px-2 py-1">
                {Array.from({ length: 24 }, (_, h) => <option key={h} value={h}>{hourLabel(h)}</option>)}
              </select>
            </label>
            <label className="flex items-center gap-2">
              <span>Stable</span>
              <select aria-label="Soak before stable" value={s.soak} disabled={busy}
                onChange={e => void save({ soak_hours: e.target.value as NeoReleaseSoak })}
                className="rounded border border-line bg-paper px-2 py-1">
                {SOAKS.map(o => <option key={o.v} value={o.v}>{o.label}</option>)}
              </select>
            </label>
          </>
        )}
      </div>
      {!ready && !on && (
        <p className="mt-2 text-[12.5px] text-ink-muted">Needs publisher mode and the signing key (see Gates).</p>
      )}
      {on && (
        <ul className="mt-3 text-[13px] text-ink">
          <li>Next release: <b>{fmtSlot(s.next_at, s.tz)}</b></li>
          {s.pending && (
            <li>In progress: {s.pending.version
              ? <>beta <span className="font-mono">{s.pending.version}</span>, heading to stable</>
              : <>building beta from <span className="font-mono">{s.pending.sha.slice(0, 10)}</span></>}</li>
          )}
          <li className="text-ink-muted">Runs as {s.by || '—'}</li>
        </ul>
      )}
      {s.events.length > 0 && (
        <details className="mt-3 text-[13px]">
          <summary className="cursor-pointer text-ink-muted">
            Last: {s.events[0].detail} ({fmtWhenRel(s.events[0].at)})
          </summary>
          <ul className="mt-2 flex flex-col gap-1">
            {s.events.map((e, i) => (
              <li key={i} className={e.kind === 'failed' || e.kind === 'paused' ? 'text-red-600' : 'text-ink'}>
                <span className="text-ink-muted">{fmtWhenRel(e.at)}</span> · {e.detail}
              </li>
            ))}
          </ul>
        </details>
      )}
      {err && <p className="mt-2 text-[13px] text-red-600">{err}</p>}
    </section>
  )
}
