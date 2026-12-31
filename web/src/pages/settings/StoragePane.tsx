import { useCallback, useEffect, useRef, useState } from 'react'
import { Check, Warning } from '@phosphor-icons/react'
import { AccentButton } from '../../components/ui/AccentButton'
import {
  ApiError, getStorage, runStorage, setStorage, type StorageRow, type StorageRun, type StorageView,
} from '../../lib/api'
import { PaneShell, useAdminPane } from './OrgPanes'

// Settings > Storage. Every setting, its text, its limits and its default come
// from the server (neo/core/storage_settings.py): no number is written here.

const GB = 1024 ** 3
const short = (n: number) => n.toFixed(1).replace(/\.0$/, '')
const size = (b: number) =>
  b >= 100 * GB ? `${Math.round(b / GB)} GB`
    : b >= GB / 10 ? `${short(b / GB)} GB`
      : b === 0 ? '0' : `${short(b / 1024 ** 2)} MB`
const when = (at: number) => new Date(at * 1000).toLocaleString([], {
  month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
})
const card = 'rounded-card border border-line bg-paper p-5'
const field = 'rounded-lg border border-line bg-canvas px-3 py-2 text-[14px] text-ink focus:border-line2 focus:outline-none'
const quiet = 'rounded-pill border border-line px-3 py-1.5 text-[13px] text-ink hover:bg-bubble disabled:opacity-50'

const POLL_MS = 1500
const START_MS = 20_000

type Values = Record<string, string | boolean>
const toDraft = (rows: StorageRow[]): Values =>
  Object.fromEntries(rows.map(r => [r.key, r.kind === 'switch' ? !!r.value : String(r.value)]))

function Source({ row }: { row: StorageRow }) {
  const text = row.source === 'saved' ? 'Saved here'
    : row.source === 'config' ? `Server config (${row.source_name})` : 'Default'
  return (
    <span className="break-all rounded-pill bg-bubble px-2 py-0.5 text-2xs text-ink-muted"
      data-testid={`source-${row.key}`}>{text}</span>
  )
}

function Row({ row, value, busy, edit, reset }: {
  row: StorageRow; value: string | boolean; busy: boolean
  edit: (v: string | boolean) => void; reset: () => void
}) {
  const id = `storage-${row.key}`
  return (
    <div className="border-t border-line py-4 first:border-t-0 first:pt-0 last:pb-0" data-testid={`row-${row.key}`}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <label htmlFor={id} className="min-w-[12rem] flex-1 text-[14px] text-ink">{row.label}</label>
        {row.kind === 'switch' ? (
          <input id={id} type="checkbox" className="h-5 w-5" checked={!!value} disabled={busy}
            onChange={e => edit(e.target.checked)} />
        ) : (
          <span className="flex items-center gap-2">
            <input id={id} value={String(value)} disabled={busy} autoComplete="off"
              inputMode={row.kind === 'number' ? 'decimal' : 'text'}
              onChange={e => edit(e.target.value)}
              className={`${row.kind === 'number' ? 'w-24' : 'w-60 max-w-full'} ${field}`} />
            {row.unit && <span className="text-[13px] text-ink-muted">{row.unit}</span>}
          </span>
        )}
      </div>
      <p className="mt-1 text-[13px] text-ink-muted">{row.help}</p>
      <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px]">
        <Source row={row} />
        {row.meaning && <span className="text-ink" data-testid={`meaning-${row.key}`}>{row.meaning}</span>}
        {row.source === 'saved' && (
          <button type="button" onClick={reset} disabled={busy}
            className="text-ink underline underline-offset-2 disabled:opacity-50">
            Reset to default ({row.reset_to})
          </button>
        )}
      </div>
    </div>
  )
}

function Kinds({ by }: { by: Record<string, { count: number; bytes: number }> }) {
  return (
    <dl className="mt-3 grid grid-cols-[1fr_auto] gap-x-4 gap-y-1 text-[13px]">
      {Object.entries(by).sort((a, b) => b[1].bytes - a[1].bytes).map(([k, x]) => (
        <div key={k} className="contents">
          <dt className="text-ink-muted first-letter:uppercase">{k} ({x.count})</dt>
          <dd className="text-right text-ink">{size(x.bytes)}</dd>
        </div>
      ))}
    </dl>
  )
}

function Usage({ v }: { v: StorageView }) {
  const { temp: t, disk } = v
  const max = t.budget ?? 0
  const at = (n: number) => `${Math.min(100, (n / max) * 100)}%`
  return (
    <section className={card}>
      <h3 className="text-[15px] font-medium text-ink">Space used</h3>
      <p className="mt-1 text-[13px] text-ink-muted" data-testid="storage-disk">
        The disk: {size(disk.used)} of {size(disk.total)} used, {size(disk.free)} free.
      </p>
      {t.bytes == null ? (
        <p className="mt-3 text-[13px] text-ink-muted">Temporary files have not been measured yet. Neo measures them once a day.</p>
      ) : (
        <p className="mt-3 text-[14px] text-ink" data-testid="storage-temp">
          <span className="font-medium">{size(t.bytes)}</span> of temporary files
          {t.budget != null && <> out of {size(t.budget)}</>}
        </p>
      )}
      {t.bytes != null && max > 0 && (
        <div className="relative mt-2 h-2 overflow-hidden rounded-full bg-bubble" role="img"
          aria-label={`${size(t.bytes)} of ${size(max)} used`}>
          <div className={`h-full rounded-full ${t.start != null && t.bytes > t.start ? 'bg-red' : 'bg-green'}`}
            style={{ width: at(t.bytes) }} />
          {t.target != null && <div className="absolute inset-y-0 w-0.5 bg-ink-muted" style={{ left: at(t.target) }} />}
          {t.start != null && <div className="absolute inset-y-0 w-0.5 bg-ink" style={{ left: at(t.start) }} />}
        </div>
      )}
      {t.bytes != null && t.start != null && t.target != null && (
        <p className="mt-2 text-2xs text-ink-muted">
          The marks: cleaning starts at {size(t.start)} and stops at {size(t.target)}.
        </p>
      )}
      <dl className="mt-3 grid grid-cols-[1fr_auto] gap-x-4 gap-y-1 text-[13px]">
        {Object.entries(t.by_kind).sort((a, b) => b[1] - a[1]).map(([k, b]) => (
          <div key={k} className="contents">
            <dt className="text-ink-muted first-letter:uppercase">{k}</dt>
            <dd className="text-right text-ink">{size(b)}</dd>
          </div>
        ))}
      </dl>
      {v.threads.length > 0 && (
        <>
          <h4 className="mt-4 text-[13px] font-medium text-ink">Biggest threads, all files</h4>
          <dl className="mt-1 grid grid-cols-[1fr_auto] gap-x-4 gap-y-1 text-[13px]">
            {v.threads.map(x => (
              <div key={x.name} className="contents">
                <dt className="min-w-0 break-words text-ink-muted">{x.name}</dt>
                <dd className="text-right text-ink">{size(x.bytes)}</dd>
              </div>
            ))}
          </dl>
        </>
      )}
      {t.at != null && <p className="mt-2 text-2xs text-ink-muted">Measured {when(t.at)}.</p>}
    </section>
  )
}

function Found({ run }: { run: StorageRun }) {
  const items = run.items ?? []
  return (
    <div className="mt-4 rounded-lg border border-line bg-canvas p-3" data-testid="storage-preview">
      <p className="text-[14px] text-ink">
        {run.freed_bytes
          ? <>Clean now would delete <span className="font-medium">{size(run.freed_bytes)}</span>.</>
          : 'There is nothing to delete now.'}
      </p>
      <p className="text-2xs text-ink-muted">Looked {when(run.at)}. Nothing was deleted.</p>
      <Kinds by={run.by_kind} />
      {items.length > 0 && (
        <details className="mt-3 text-[13px]">
          <summary className="cursor-pointer text-ink">Show the folders</summary>
          <ul className="mt-2 max-h-72 overflow-y-auto">
            {items.map(i => (
              <li key={i.path} className="flex gap-3 py-0.5">
                <span className="min-w-0 flex-1 break-all text-ink-muted">{i.path}</span>
                <span className="shrink-0 text-ink">{size(i.bytes)}</span>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  )
}

function Last({ run }: { run: StorageRun | null }) {
  const r = run?.last_removal
  return (
    <div className="mt-4 border-t border-line pt-4 text-[13px]" data-testid="storage-last">
      <h4 className="font-medium text-ink">Last cleaning</h4>
      {!run && <p className="mt-1 text-ink-muted">None yet.</p>}
      {run && (
        <p className="mt-1 text-ink-muted">
          Checked {when(run.at)}.{' '}
          {r ? `Last deleted something ${when(r.at)}: ${size(r.freed_bytes)}.` : 'Nothing had to be deleted.'}
        </p>
      )}
      {run?.reason && <p className="mt-1 text-orange-deep">{run.reason}</p>}
      {r && <Kinds by={r.by_kind} />}
    </div>
  )
}

export function StoragePane() {
  const [v, setV] = useState<StorageView | null>(null)
  const [d, setD] = useState<Values>({})
  const [denied, setDenied] = useState(false)
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [work, setWork] = useState<'' | 'preview' | 'clean'>('')
  const [seen, setSeen] = useState(false)       // show only a preview made on this visit
  const here = useRef(true)
  useEffect(() => { here.current = true; return () => { here.current = false } }, [])

  const fetchData = useCallback((signal?: AbortSignal) =>
    getStorage(signal).then(x => { setV(x); setD(toDraft(x.rows)) }, e => {
      if (e instanceof ApiError && e.status === 403) setDenied(true)
      else throw e
    }), [])
  const { role, error, setError } = useAdminPane(fetchData)
  const fail = (e: unknown) =>
    setError(e instanceof Error ? e.message : 'That did not work. Try again.')

  const base = v ? toDraft(v.rows) : {}
  const changed = Object.keys(d).filter(k => d[k] !== base[k])

  /** null = back to the default. A reset keeps what is typed elsewhere. */
  const send = async (changes: Record<string, string | boolean | null>) => {
    setSaving(true); setSaved(false)
    try {
      const x = await setStorage(changes)
      const fresh = toDraft(x.rows)
      setD(old => Object.fromEntries(Object.keys(fresh).map(k =>
        [k, k in changes || !changed.includes(k) ? fresh[k] : old[k]])))
      setV(x); setError(null); setSaved(true); setSeen(false)
    } catch (e) { fail(e) } finally { setSaving(false) }
  }

  const start = async (what: 'preview' | 'clean') => {
    const stamp = (x: StorageView | null) => (what === 'preview' ? x?.preview : x?.last)
    const before = JSON.stringify(stamp(v) ?? null)
    setWork(what); setError(null)
    try {
      await runStorage(what)
      const t0 = Date.now()
      let ran = false
      while (here.current) {
        await new Promise(r => setTimeout(r, POLL_MS))
        const x = await getStorage()
        if (!here.current) return
        setV(x)
        ran = ran || x.running
        if (!x.running && JSON.stringify(stamp(x) ?? null) !== before) {
          setSeen(what === 'preview')
          break
        }
        if (!x.running && (ran || Date.now() - t0 > START_MS)) {
          throw new Error('It ended without a result. The server log says why.')
        }
      }
    } catch (e) { fail(e) } finally { if (here.current) setWork('') }
  }

  // A cleaning that something else started (a save, a job, the minute check): look
  // until it ends, or the buttons would stay off.
  const other = !!v?.running && !work
  useEffect(() => {
    if (!other) return
    const t = setInterval(() => { getStorage().then(x => { if (here.current) setV(x) }, () => {}) }, POLL_MS)
    return () => clearInterval(t)
  }, [other])

  const busy = saving || !!work || !!v?.running
  return (
    <PaneShell title="Storage" role={role} error={error}
      blurb="How much space Neo's temporary files may take, and what it deletes by itself.">
      {denied && (
        <p className={`${card} text-[13px] text-ink-muted`}>
          Only a super admin can see and change storage settings.
        </p>
      )}
      {v && (
        <div className="flex flex-col gap-4">
          {v.state === 'unreadable' && (
            <p className="flex gap-2 rounded-card border border-line bg-paper px-4 py-3 text-[13px] text-orange-deep" role="alert">
              <Warning size={16} weight="bold" className="mt-0.5 shrink-0" />
              <span className="min-w-0 break-words">{v.reason} Neo deletes nothing until this is fixed. Saving new values here replaces damaged ones.</span>
            </p>
          )}
          <Usage v={v} />

          <section className={card} data-testid="storage-explain">
            <h3 className="text-[15px] font-medium text-ink">What happens now</h3>
            <ul className="mt-2 list-disc space-y-1 pl-5 text-[13px] text-ink">
              {v.explain.map(x => <li key={x}>{x}</li>)}
            </ul>
            <p className="mt-3 text-[13px] text-ink-muted"><span className="font-medium text-ink">Never deleted:</span> {v.kept}</p>
            <div className="mt-4 flex flex-wrap items-center gap-2">
              <button type="button" className={quiet} disabled={busy} onClick={() => void start('preview')}>
                {work === 'preview' ? 'Looking…' : 'Preview'}
              </button>
              <button type="button" className={quiet} disabled={busy || v.state === 'unreadable'}
                onClick={() => void start('clean')}>
                {work === 'clean' ? 'Cleaning…' : 'Clean now'}
              </button>
              <span className="text-2xs text-ink-muted">
                {v.running && !work ? 'A cleaning is running.' : 'Preview lists what would go and deletes nothing.'}
              </span>
            </div>
            {seen && v.preview && <Found run={v.preview} />}
            <Last run={v.last} />
          </section>

          <section className={card}>
            <h3 className="mb-4 text-[15px] font-medium text-ink">Settings</h3>
            {v.rows.map(r => (
              <Row key={r.key} row={r} value={d[r.key] ?? ''} busy={saving}
                edit={x => { setD(o => ({ ...o, [r.key]: x })); setSaved(false) }}
                reset={() => void send({ [r.key]: null })} />
            ))}
          </section>

          <div className="flex flex-wrap items-center gap-3">
            <AccentButton onClick={() => void send(Object.fromEntries(changed.map(k => [k, d[k]])))}
              disabled={saving || changed.length === 0}>
              {saving ? 'Saving…' : 'Save'}
            </AccentButton>
            {error && changed.length > 0 && <span className="text-[13px] text-red" role="alert">{error}</span>}
            {saved && changed.length === 0 && (
              <span className="inline-flex items-center gap-1 text-[13px] text-green-deep">
                <Check size={14} weight="bold" /> Saved. It counts from now on.
              </span>
            )}
          </div>
        </div>
      )}
    </PaneShell>
  )
}
