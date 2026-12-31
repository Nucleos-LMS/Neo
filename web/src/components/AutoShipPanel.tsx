import { useCallback, useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { Link } from 'react-router-dom'
import {
  getAutoShip, getAutoShipQueue, setAutoShip,
  type AutoShipQueue, type AutoShipState,
} from '../lib/api'
import { autoShipHoldText, branchTitle } from '../lib/selfmod'

/**
 * Auto-ship on the Approve & ship page: approving each card one by
 * one was slow.
 *
 * Two switches. The INSTANCE switch lets super admins use auto-ship at all;
 * the personal one ("Auto-ship mine") approves the waiting cards in threads
 * YOU own, in one batch, once N are waiting or the oldest has waited M
 * minutes, whichever comes first. Every gate still runs.
 *
 * Always visible to a super admin (the panel used to render
 * NOTHING while loading and on any error, so a slow read made the settings
 * vanish without a word). Loading shows a row, an
 * error shows the reason and Retry, and only a real 403 (not a super admin)
 * hides it. The switches load on their own; the queue (slow: a live engine
 * read per card) loads after them.
 */
type Phase =
  | { k: 'loading' }
  | { k: 'error'; message: string }
  | { k: 'hidden' }
  | { k: 'ready' }

type QueuePhase =
  | { k: 'idle' }
  | { k: 'loading' }
  | { k: 'ready'; q: AutoShipQueue | null }
  | { k: 'error'; message: string }

const isForbidden = (e: unknown) =>
  typeof e === 'object' && e !== null && (e as { status?: unknown }).status === 403
const msgOf = (e: unknown, fallback: string) =>
  e instanceof Error && e.message ? e.message : fallback

export function AutoShipPanel() {
  const [s, setS] = useState<AutoShipState | null>(null)
  const [phase, setPhase] = useState<Phase>({ k: 'loading' })
  const [qp, setQp] = useState<QueuePhase>({ k: 'idle' })
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const alive = useRef(true)
  const seq = useRef(0)

  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])

  const loadQueue = useCallback(async (fresh = false) => {
    const my = ++seq.current
    setQp({ k: 'loading' })
    try {
      const r = await getAutoShipQueue(undefined, fresh)
      if (alive.current && my === seq.current) setQp({ k: 'ready', q: r.queue })
    } catch (e) {
      if (alive.current && my === seq.current) {
        setQp({ k: 'error', message: msgOf(e, 'Could not load the queue.') })
      }
    }
  }, [])

  // A payload that carries a cached queue uses it; one without leaves the
  // queue to load separately (only when it would be shown: "mine" is on).
  const take = useCallback((next: AutoShipState) => {
    setS(next)
    if (next.queue !== undefined) {
      seq.current++
      setQp({ k: 'ready', q: next.queue })
    } else if (next.mine) {
      void loadQueue()
    }
  }, [loadQueue])

  const load = useCallback(async () => {
    setPhase({ k: 'loading' })
    try {
      const next = await getAutoShip()
      if (!alive.current) return
      take(next)
      setPhase({ k: 'ready' })
    } catch (e) {
      if (!alive.current) return
      setPhase(isForbidden(e)
        ? { k: 'hidden' }
        : { k: 'error', message: msgOf(e, 'Could not load auto-ship settings.') })
    }
  }, [take])

  useEffect(() => { void load() }, [load])

  if (phase.k === 'hidden') return null
  if (phase.k === 'loading' && !s) {
    return (
      <div className="mt-3 rounded-card border border-line bg-canvas px-3 py-2.5"
        data-testid="auto-ship-loading" role="status">
        <span className="text-[13px] font-medium text-ink">Auto-ship</span>
        <p className="text-[12px] text-ink-muted">Loading auto-ship settings...</p>
      </div>
    )
  }
  if (phase.k === 'error' || !s) {
    return (
      <div className="mt-3 rounded-card border border-line bg-canvas px-3 py-2.5"
        data-testid="auto-ship-error" role="alert">
        <span className="text-[13px] font-medium text-ink">Auto-ship</span>
        <p className="text-[12px] text-red">
          Couldn&rsquo;t load auto-ship settings
          {phase.k === 'error' ? `: ${phase.message}` : '.'}
        </p>
        <button type="button" onClick={() => void load()}
          className="mt-1 rounded-pill border border-line bg-paper px-3 py-1 text-[12px] text-ink">
          Retry
        </button>
      </div>
    )
  }

  async function save(patch: Parameters<typeof setAutoShip>[0]) {
    if (saving) return
    setSaving(true)
    setErr(null)
    try {
      take(await setAutoShip(patch))
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setSaving(false)
    }
  }

  const waitLabel = (m: string) => (Number(m) >= 60 ? `${Number(m) / 60}h` : `${m} min`)
  const queue = qp.k === 'ready' ? qp.q : null
  const oldestMins = queue?.oldest_since
    ? Math.max(0, Math.round((Date.now() / 1000 - queue.oldest_since) / 60))
    : null

  return (
    <div className="mt-3 rounded-card border border-line bg-canvas px-3 py-2.5">
      <Row
        label="Auto-ship mine"
        hint={s.enabled
          ? `Approves the waiting cards in threads you own, in one batch: at ${s.batch} cards or after ${waitLabel(s.wait_mins)}, whichever comes first. Every gate still runs.`
          : 'Turn on auto-ship for this instance first.'}
        on={s.mine}
        disabled={saving || (!s.enabled && !s.mine)}
        onToggle={() => void save({ mine: !s.mine })}
      />
      {s.mine && qp.k === 'loading' && (
        <p className="mt-1 text-[12px] text-ink-muted" data-testid="auto-ship-queue-loading">
          Checking your waiting cards...
        </p>
      )}
      {s.mine && (qp.k === 'error' || (qp.k === 'ready' && qp.q === null)) && (
        <p className="mt-1 text-[12px] text-red">
          Couldn&rsquo;t read your waiting cards{qp.k === 'error' ? `: ${qp.message}` : '.'}{' '}
          <button type="button" className="underline" onClick={() => void loadQueue(true)}>
            Retry
          </button>
        </p>
      )}
      {s.mine && queue && (
        <p className="mt-1 text-[12px] text-ink-muted">
          {queue.waiting === 0
            ? ((queue.cards ?? []).some(c => c.state !== 'waiting')
                ? 'Nothing of yours is ready to ship; the cards below need resolving first.'
                : 'Nothing of yours is waiting.')
            : `${queue.waiting} of yours waiting${oldestMins != null ? `, oldest ${oldestMins} min` : ''}.`}
        </p>
      )}
      {s.mine && queue?.cards && queue.cards.length > 0 && (
        // Each card says WHY it has not shipped (cards sat for
        // hours behind a stale row and nothing on screen said so).
        <ul className="mt-1 flex flex-col gap-1" data-testid="auto-ship-cards">
          {queue.cards.map(c => {
            const why = autoShipHoldText(c.hold, Date.now() / 1000)
            return (
              <li key={`${c.task_number}-${c.branch}`} className="text-[12px]">
                <Link to={`/tasks/${c.task_number}`} className="text-ink underline">{branchTitle(c.branch)}</Link>
                <span className={clsx('ml-1', c.state === 'refused' ? 'text-red' : 'text-ink-muted')}>
                  {why ?? (c.state === 'waiting' ? 'Waiting for the next check.' : '')}
                </span>
              </li>
            )
          })}
        </ul>
      )}
      <details className="mt-2">
        <summary className="cursor-pointer text-[12px] text-ink-muted">Instance settings</summary>
        <div className="mt-2 flex flex-col gap-2">
          <Row
            label="Allow auto-ship on this instance"
            hint="Super admins can then turn on auto-ship for their own promotions."
            on={s.enabled}
            disabled={saving}
            onToggle={() => void save({ enabled: !s.enabled })}
          />
          <Pick label="Ship at" value={s.batch} options={s.options.batch} fmt={v => `${v} cards`}
            disabled={saving} onPick={v => void save({ batch: v })} />
          <Pick label="Or after" value={s.wait_mins} options={s.options.wait_mins} fmt={waitLabel}
            disabled={saving} onPick={v => void save({ wait_mins: v })} />
          <Pick label="Hold while load per CPU is over" value={s.max_load} options={s.options.max_load}
            fmt={v => (v === 'off' ? 'never hold' : v)}
            disabled={saving} onPick={v => void save({ max_load: v })} />
          <p className="text-[12px] text-ink-muted">
            Nothing ships while another promotion is running. A held queue ships
            anyway once it reaches twice the batch or three times the wait.
          </p>
        </div>
      </details>
      {err && <p className="mt-1 text-[12px] text-red">{err}</p>}
    </div>
  )
}

function Row({ label, hint, on, disabled, onToggle }: {
  label: string; hint: string; on: boolean; disabled: boolean; onToggle: () => void
}) {
  return (
    <div className="flex items-center justify-between gap-3">
      <div className="min-w-0">
        <span className="text-[13px] font-medium text-ink">{label}</span>
        <p className="text-[12px] text-ink-muted">{hint}</p>
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={on}
        aria-label={label}
        disabled={disabled}
        onClick={onToggle}
        className={clsx(
          'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
          on ? 'bg-echo' : 'bg-line',
          disabled && 'opacity-60',
        )}
      >
        <span className={clsx(
          'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
          on ? 'translate-x-6' : 'translate-x-1',
        )} />
      </button>
    </div>
  )
}

function Pick({ label, value, options, fmt, disabled, onPick }: {
  label: string; value: string; options: string[]; fmt: (v: string) => string
  disabled: boolean; onPick: (v: string) => void
}) {
  return (
    <label className="flex items-center justify-between gap-3 text-[13px] text-ink">
      <span>{label}</span>
      <select
        value={value}
        disabled={disabled}
        onChange={e => onPick(e.target.value)}
        className="rounded-pill border border-line bg-paper px-2 py-1 text-[13px]"
      >
        {options.map(o => <option key={o} value={o}>{fmt(o)}</option>)}
      </select>
    </label>
  )
}
