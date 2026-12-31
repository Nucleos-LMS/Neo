import { useEffect, useState } from 'react'
import clsx from 'clsx'
import type { Msg, Pin } from '../../lib/api'
import { startPoll } from '../../lib/poll'
import {
  clockTime,
  fmtAgo,
  runStateView,
  useBrowserRunState,
  type StateView,
  type Tone,
} from '../../lib/runState'

/**
 * ONE STATE CHIP for a card: Live / Finished HH:MM / Stopped — computed by
 * the server, never by the run (a pinned browser card
 * that ended 30 min earlier read "Recorded"; a pinned progress card kept
 * saying "job alive" after its feed had stopped). The pinned dock shows it in
 * every card's header so a dead thing never looks like a live one.
 */

const TONE: Record<Tone, string> = {
  live: 'bg-red/10 text-red',
  idle: 'bg-amber/15 text-amber',
  done: 'bg-bubble text-ink-soft',
  failed: 'bg-red/10 text-red',
  dead: 'bg-red/10 text-red',
  unknown: 'bg-bubble text-ink-muted',
}

/** Re-render every `ms` while `on` — "updated Ns ago" must keep counting. */
export function useTick(on: boolean, ms = 1000): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!on) return
    const t = window.setInterval(() => setNow(Date.now()), ms)
    return () => window.clearInterval(t)
  }, [on, ms])
  return on ? now : Date.now()
}

export function StateChip({ view, testId }: { view: StateView; testId?: string }) {
  return (
    <span
      data-testid={testId}
      data-tone={view.tone}
      className={clsx(
        'inline-flex shrink-0 items-center gap-1.5 rounded-pill px-2 py-0.5 text-2xs font-semibold',
        TONE[view.tone],
      )}
    >
      {view.tone === 'live' && (
        <span className="relative flex h-1.5 w-1.5">
          <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-red opacity-60" />
          <span className="relative inline-flex h-1.5 w-1.5 rounded-full bg-red" />
        </span>
      )}
      {view.short}
    </span>
  )
}

function BrowserPinChip({ task, run }: { task: number; run: string }) {
  const snap = useBrowserRunState(task, run)
  const now = useTick(snap.st?.state === 'live')
  if (!snap.st) return null
  return <StateChip view={runStateView(snap.st, snap.receivedAt, now)} testId="pin-state" />
}

// -- progress cards ----------------------------------------------------------------

type Feed = { updated?: number | string; done?: boolean; job?: string; watch?: unknown }
type Liveness = { state?: string; exit?: number | string | null; last_activity_secs?: number | null }

/** Feed age >5 min while not done = it stopped telling us anything. */
export const FEED_SILENT_SECS = 5 * 60

function feedMs(updated: Feed['updated']): number | null {
  if (updated == null || updated === '') return null
  if (typeof updated === 'number') return updated > 1e11 ? updated : updated * 1000
  const t = Date.parse(updated)
  return Number.isNaN(t) ? null : t
}

export function progressSrc(meta: Record<string, unknown> | undefined, task: number): string {
  const raw = String(meta?.source ?? '')
  const file = String(meta?.file ?? '')
  if (raw && raw.startsWith('/')) return raw
  if (file) return `/api/tasks/${task}/attachments/${encodeURIComponent(file)}`
  return ''
}

/** The pinned progress card's chip. Prefers the server's job liveness
 *  (/api/tasks/<n>/job-liveness — /proc + the job's files) when the feed
 *  names a job and the route exists; otherwise judges the feed's own stamp. */
export function progressView(
  feed: Feed | null,
  live: Liveness | null,
  feedAt: number | null,
  now: number,
): StateView | null {
  switch (live?.state) {
    case 'running':
      return { tone: 'live', text: 'Job alive', short: 'Live' }
    case 'hung':
      return { tone: 'idle', text: 'Possibly hung', short: 'Possibly hung' }
    case 'stopped':
      return {
        tone: 'dead',
        text: `Job stopped${live.exit != null ? ` (exit ${live.exit})` : ''}`,
        short: 'Stopped',
      }
    case 'finished':
      return { tone: 'done', text: `Finished ${clockTime(feedAt)}`, short: `Finished ${clockTime(feedAt)}` }
  }
  if (!feed) return null
  if (feed.done) {
    return { tone: 'done', text: `Finished ${clockTime(feedAt)}`, short: `Finished ${clockTime(feedAt)}` }
  }
  if (feedAt == null) return null
  const age = Math.max(0, (now - feedAt) / 1000)
  if (age > FEED_SILENT_SECS) {
    const m = Math.floor(age / 60)
    const t = `No update for ${m < 60 ? `${m} min` : `${(m / 60).toFixed(1)} h`}`
    return { tone: 'idle', text: t, short: t }
  }
  return { tone: 'unknown', text: `Updated ${fmtAgo(age)}`, short: `Updated ${fmtAgo(age)}` }
}

function ProgressPinChip({ task, meta }: { task: number; meta: Record<string, unknown> | undefined }) {
  const src = progressSrc(meta, task)
  const [feed, setFeed] = useState<Feed | null>(null)
  const [live, setLive] = useState<Liveness | null>(null)
  const now = useTick(true, 15_000)
  // Primitive deps: the pin list re-fetches and hands us a NEW meta object
  // each time, which must not restart the poll.
  const metaJob = typeof meta?.job === 'string' ? meta.job : ''
  const metaWatch = JSON.stringify(Array.isArray(meta?.watch) ? meta.watch : [])
  useEffect(() => {
    if (!src) return
    let noRoute = false
    const h = startPoll(
      async signal => {
        const r = await fetch(src, { credentials: 'include', signal })
        if (!r.ok) throw new Error(`feed ${r.status}`)
        const d = (await r.json()) as Feed
        setFeed(d)
        const job = d?.job || metaJob
        if (job && !noRoute) {
          const q = new URLSearchParams({ job: String(job) })
          const w = d?.watch ?? (JSON.parse(metaWatch) as unknown)
          if (Array.isArray(w)) w.filter(x => typeof x === 'string' && x).slice(0, 8).forEach(x => q.append('watch', String(x)))
          const lr = await fetch(`/api/tasks/${task}/job-liveness?${q}`, { credentials: 'include', signal })
          if (lr.ok) setLive((await lr.json()) as Liveness)
          else if (lr.status === 404 || lr.status === 405) noRoute = true // route not on this server
        }
        if (d?.done) h.stop()
      },
      { intervalMs: 15_000 },
    )
    return () => h.stop()
  }, [src, task, metaJob, metaWatch])
  const v = progressView(feed, live, feedMs(feed?.updated), now)
  return v ? <StateChip view={v} testId="pin-state" /> : null
}

/** The run id a browser card's meta names (`run`, or `manifest` bw_<run>.json). */
export function runOfMeta(meta: Record<string, unknown> | undefined): string {
  const run = String(meta?.run ?? '')
  if (run) return run
  const m = /^bw_(.+)\.json$/.exec(String(meta?.manifest ?? ''))
  return m ? m[1] : ''
}

/** The chip for a pinned card's header, or nothing for card types with no
 *  running state (a draft, a message). */
export function PinStateChip({ pin }: { pin: Pin }) {
  const m = pin.message as Msg | null | undefined
  if (!pin.available || !m || m.kind !== 'draft') return null
  const meta = m.draft_meta as Record<string, unknown> | undefined
  const type = String(meta?.type ?? '')
  if (type === 'browser') {
    const run = runOfMeta(meta)
    return run ? <BrowserPinChip task={Number(pin.task)} run={run} /> : null
  }
  if (type === 'progress' || type === 'status') {
    return <ProgressPinChip task={Number(pin.task)} meta={meta} />
  }
  return null
}
