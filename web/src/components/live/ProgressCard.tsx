import { useCallback, useEffect, useRef, useState } from 'react'
import { startPoll } from '../../lib/poll'
import { limitedFetch } from '../../lib/fetchLimit'
import { useNearViewport } from '../../lib/nearViewport'
import { ArrowClockwise, CheckCircle, Pause, Play, Warning, XCircle } from '@phosphor-icons/react'
import clsx from 'clsx'
import type { DraftMeta } from '../../lib/api'

/**
 * A LIVE STATUS BAR FOR A LONG-RUNNING JOB, AS A CARD IN THE THREAD.
 *
 * For pipelines whose stages run for hours: an interactive status bar that
 * can be seen as a card in the thread.
 *
 * Three decisions worth keeping:
 *
 *  1. NOTHING IS COPIED INTO THE CARD. The meta holds a `source` URL and a
 *     title; every number is re-fetched from that URL on a timer. A progress
 *     bar pasted into a message is wrong within seconds, which is the whole
 *     reason prose status updates fail — the same lesson as the thread card.
 *  2. THE FEED IS A PLAIN JSON FILE IN THE TASK'S ATTACHMENTS. No new backend
 *     route: `/api/tasks/<n>/attachments/<file>` already serves same-origin,
 *     access-checked files. So any script — a pipeline step, a cron, a walker
 *     — reports progress by writing one small JSON file, with no deploy.
 *  3. A STALLED JOB MUST NOT RENDER AS A RUNNING ONE. If the feed's own
 *     `updated` stamp stops advancing while a stage still claims "running",
 *     the card says STALLED. Neo's long jobs fail by HANGING, not by
 *     exiting (the same reason neo/web/app.py carries a watchdog): a long
 *     batch job can die partway through and every later report still
 *     describe it as healthy, because nothing checks
 *     whether the number has moved. A status display that cannot say "this
 *     stopped" is worse than none.
 *     BUT the verdict must be about the JOB, not the viewer: the age is only
 *     judged against a feed this card fetched moments ago. A hidden tab or
 *     locked phone skips polls, so on return the last numbers are old for
 *     the viewer's reasons; that is "refreshing", never "the job may have
 *     died".
 *     A failed fetch likewise says "feed unreachable", not "job died".
 *
 *  4. THE LIVENESS LINE IS THE TRUTH; THE BAR IS NOT. A card stuck at one
 *     number cannot say whether the job died, hung or is nearly done.
 *     `updated` is stamped by whatever writes the feed — often a
 *     separate feed process — so it stays fresh while the real job is dead,
 *     and a bar that moves only on milestones looks frozen while the job is
 *     fine. When the feed (or the marker) names its detached job ("job") or
 *     paths it writes ("watch"), the card asks the SERVER
 *     (/api/tasks/<n>/job-liveness — /proc + the job's own files, scoped to
 *     this task's workspace) and leads with what it says: alive (green),
 *     possibly hung (amber, >15 min with no activity), or stopped (red,
 *     process gone without done=true).
 *
 * Feed shape (every field optional except stages[].label):
 *   {"updated": <epoch secs | ISO string>, "headline": "...", "done": false,
 *    "job": "<tools/detach.py job name>", "watch": ["lanes/x/out", "..."],
 *    "stats": [{"label":"Spend","value":"$12.40"}],
 *    "stages": [{"key":"li","label":"Import","done":3,"total":10,
 *                "state":"running|done|failed|queued|paused|stalled",
 *                "note":"~40s/profile","eta":"~1h20m","detail":["…","…"]}]}
 */

type Stage = {
  key?: string
  label?: string
  done?: number
  total?: number
  state?: string
  note?: string
  eta?: string
  detail?: unknown
}
type Feed = {
  updated?: number | string
  headline?: string
  done?: boolean
  stages?: Stage[]
  stats?: { label?: string; value?: unknown }[]
  error?: string
  job?: string
  watch?: string[]
}

/** What the server says about the process behind the card
 *  (neo/core/job_liveness.py). Never written by the job itself. */
export type Liveness = {
  state?: 'running' | 'hung' | 'stopped' | 'finished' | 'unknown'
  alive?: boolean
  pid_exists?: boolean
  exit?: number | string | null
  done?: boolean
  running_secs?: number | null
  last_activity_secs?: number | null
  error?: string
}

export function livenessUrl(
  taskNumber: number | string | undefined,
  job: unknown,
  watch: unknown,
): string {
  if (taskNumber == null) return ''
  const q = new URLSearchParams()
  if (typeof job === 'string' && job) q.set('job', job)
  if (Array.isArray(watch)) watch.filter(w => typeof w === 'string' && w).slice(0, 8).forEach(w => q.append('watch', w as string))
  if (![...q.keys()].length) return ''
  return `/api/tasks/${taskNumber}/job-liveness?${q}`
}

function fmtDur(s: number): string {
  if (s < 60) return `${Math.round(s)}s`
  if (s < 3600) return `${Math.round(s / 60)}m`
  const h = Math.floor(s / 3600)
  const m = Math.round((s % 3600) / 60)
  return m ? `${h}h ${m}m` : `${h}h`
}

/** The card's top line. `tone` drives colour; null = nothing to say. */
export function livenessLine(
  l: Liveness | null,
  feedDone: boolean,
): { tone: 'green' | 'amber' | 'red' | 'muted'; text: string } | null {
  if (!l || l.error) return null
  const run = l.running_secs != null ? `running ${fmtDur(l.running_secs)}` : ''
  const act =
    l.last_activity_secs != null ? `last activity ${fmtAge(l.last_activity_secs)}` : ''
  if (l.state === 'running') {
    return { tone: 'green', text: ['Job alive', run, act].filter(Boolean).join(' · ') }
  }
  if (l.state === 'hung') {
    const quiet = l.last_activity_secs != null ? `no activity in ${fmtDur(l.last_activity_secs)}` : 'no recent activity'
    return { tone: 'amber', text: ['Possibly hung', quiet, run].filter(Boolean).join(' · ') }
  }
  if (feedDone) return null
  if (l.state === 'stopped') {
    const why = l.exit == null ? 'killed, no exit code' : l.exit === 'died' ? 'died' : `exit ${l.exit}`
    return { tone: 'red', text: `Job stopped (${why})${act ? ` · ${act}` : ''}` }
  }
  if (l.state === 'finished') {
    return { tone: 'muted', text: 'Job finished (exit 0); the feed has not marked it done' }
  }
  if (l.state === 'unknown') {
    return { tone: 'muted', text: 'Job not started yet' }
  }
  return null
}

const TONE: Record<string, string> = {
  green: 'text-green',
  amber: 'text-amber',
  red: 'text-red',
  muted: 'text-ink-muted',
}

/** Seconds since the feed last said anything, or null when it carries no
 *  stamp (a feed with no `updated` can't be judged stale — don't guess). */
function ageSecs(updated: number | string | undefined): number | null {
  if (updated == null || updated === '') return null
  let ms: number
  if (typeof updated === 'number') {
    // Accept seconds or milliseconds — a writer that passes time.time() and
    // one that passes Date.now() must both work.
    ms = updated > 1e11 ? updated : updated * 1000
  } else {
    const t = Date.parse(updated)
    if (Number.isNaN(t)) return null
    ms = t
  }
  return Math.max(0, (Date.now() - ms) / 1000)
}

function fmtAge(s: number): string {
  if (s < 10) return 'just now'
  if (s < 60) return `${Math.round(s)}s ago`
  if (s < 3600) return `${Math.round(s / 60)}m ago`
  return `${(s / 3600).toFixed(1)}h ago`
}

const BAR: Record<string, string> = {
  done: 'bg-green',
  failed: 'bg-red',
  stalled: 'bg-amber',
  paused: 'bg-ink-muted',
  queued: 'bg-ink-muted/50',
  running: 'bg-blue',
}

export function ProgressCard({
  meta,
  taskNumber,
}: {
  meta: DraftMeta | undefined
  taskNumber?: number | string
}) {
  const title = String(meta?.title ?? 'Progress')
  // `source` wins; otherwise `file` names an attachment of THIS task. Only
  // same-origin paths are followed — a card must not be able to point the
  // viewer's browser at an arbitrary host.
  const raw = String(meta?.source ?? '')
  const file = String(meta?.file ?? '')
  const src =
    raw && raw.startsWith('/')
      ? raw
      : file && taskNumber != null
        ? `/api/tasks/${taskNumber}/attachments/${encodeURIComponent(file)}`
        : ''
  const pollSecs = Math.max(3, Number(meta?.poll_secs ?? 10) || 10)
  // An inline snapshot keeps the card meaningful with no feed at all (and is
  // what the card renders before the first fetch lands).
  const inline: Feed = {
    headline: typeof meta?.headline === 'string' ? meta.headline : undefined,
    stages: Array.isArray(meta?.stages) ? (meta.stages as Stage[]) : undefined,
    stats: Array.isArray(meta?.stats) ? (meta.stats as Feed['stats']) : undefined,
  }

  const [feed, setFeed] = useState<Feed | null>(inline.stages ? inline : null)
  const [err, setErr] = useState<string>('')
  const [live, setLive] = useState(true)
  const [busy, setBusy] = useState(false)
  const [open, setOpen] = useState<Record<string, boolean>>({})
  const [, tick] = useState(0)
  const alive = useRef(true)
  // Client clock of the last SUCCESSFUL fetch. The stalled verdict needs it.
  const [okAt, setOkAt] = useState<number | null>(null)
  const [lv, setLv] = useState<Liveness | null>(null)

  const load = useCallback(
    async (signal?: AbortSignal) => {
      if (!src) return
      setBusy(true)
      try {
        const r = await limitedFetch(src, { credentials: 'include', signal, cache: 'no-store' })
        if (!r.ok) throw new Error(`feed ${r.status}`)
        const d = (await r.json()) as Feed
        if (!alive.current) return
        setFeed(d)
        setOkAt(Date.now())
        setErr('')
        // The feed (or the marker) names its job; the SERVER says whether it
        // lives. A failed probe hides the line rather than guessing.
        // A feed that says it is done needs no liveness probe (
        // 99 probes per open of an earlier task, most for long-finished jobs).
        const lu = d?.done
          ? ''
          : livenessUrl(taskNumber, d?.job ?? meta?.job, d?.watch ?? meta?.watch)
        if (lu) {
          try {
            const lr = await limitedFetch(lu, { credentials: 'include', signal, cache: 'no-store' })
            const lj = lr.ok ? ((await lr.json()) as Liveness) : null
            if (alive.current) setLv(lj)
          } catch (e) {
            if ((e as Error)?.name !== 'AbortError' && alive.current) setLv(null)
          }
        } else {
          setLv(null)
        }
      } catch (e) {
        if (!alive.current || (e as Error)?.name === 'AbortError') return
        // Keep the last good numbers on screen and label them, rather than
        // blanking the card on one flaky poll.
        setErr(String((e as Error)?.message || e))
      } finally {
        if (alive.current) setBusy(false)
      }
    },
    // meta.job / meta.watch are read through the stable key below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [src, taskNumber, JSON.stringify([meta?.job ?? null, meta?.watch ?? null])],
  )

  // Nothing is fetched until the card is near the viewport (a
  // thread with ~100 progress cards fetched every feed and liveness on open,
  // hundreds of messages above where the reader was).
  const cardRef = useRef<HTMLDivElement | null>(null)
  const near = useNearViewport(cardRef, 600, !!src)

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  useEffect(() => {
    if (!near) return
    const ctrl = new AbortController()
    load(ctrl.signal)
    return () => ctrl.abort()
  }, [load, near])

  const finished = !!feed?.done
  // A feed whose every stage ended (done or failed) is as settled as one
  // that says done: it is read once and never polled again.
  const settled =
    finished ||
    (Array.isArray(feed?.stages) &&
      feed!.stages!.length > 0 &&
      feed!.stages!.every(s => ['done', 'failed'].includes(String(s.state ?? '').toLowerCase())))
  // Through startPoll: never overlapping, bounded, capped
  // page-wide. The mount effect above does the first read, so this one
  // starts after one interval.
  useEffect(() => {
    if (!src || !live || settled || !near) return
    const h = startPoll(signal => {
      // Don't poll a hidden tab — a backgrounded thread shouldn't hammer the
      // feed for hours.
      if (typeof document !== 'undefined' && document.hidden) return undefined
      return load(signal)
    }, { intervalMs: pollSecs * 1000, immediate: false })
    return h.stop
  }, [src, live, settled, near, pollSecs, load])

  // Coming back to the tab (unlock, tab switch) refreshes at once instead of
  // showing minutes-old numbers until the next interval. NOT on window
  // 'focus': every click back into the window refetched every
  // card in the thread, and visibilitychange already covers a real return.
  useEffect(() => {
    if (!src || !live || settled || !near || typeof document === 'undefined') return
    const onShow = () => {
      if (!document.hidden) load()
    }
    document.addEventListener('visibilitychange', onShow)
    return () => {
      document.removeEventListener('visibilitychange', onShow)
    }
  }, [src, live, settled, near, load])

  // Re-render on a slow beat so "updated 40s ago" ages even between polls.
  useEffect(() => {
    const id = setInterval(() => tick(n => n + 1), 5000)
    return () => clearInterval(id)
  }, [])

  const stages: Stage[] = Array.isArray(feed?.stages) ? feed!.stages! : []
  const age = ageSecs(feed?.updated)
  // Stale = the feed stopped advancing while still claiming work in flight.
  // Generous threshold (6 polls, floor 90s) so a slow step is not libelled.
  const staleAfter = Math.max(90, pollSecs * 6)
  // Only trust the age when THIS card fetched the feed recently and the fetch
  // worked; otherwise the old stamp reflects the viewer, not the job.
  const fresh =
    !err && okAt != null && (Date.now() - okAt) / 1000 <= pollSecs * 2.5
  const refreshing =
    !finished && live && !!src && !err && !fresh && age != null && age > staleAfter
  const truth = livenessLine(lv, finished)
  const stalled =
    !finished &&
    lv?.state !== 'running' &&
    fresh &&
    age != null &&
    age > staleAfter &&
    stages.some(s => (s.state ?? 'running') === 'running')

  const totalDone = stages.reduce((a, s) => a + (Number(s.done) || 0), 0)
  const totalAll = stages.reduce((a, s) => a + (Number(s.total) || 0), 0)
  const overall = totalAll > 0 ? Math.min(100, (totalDone / totalAll) * 100) : null

  return (
    <div ref={cardRef} className="px-4 sm:px-8">
      <article
        aria-label={title}
        className="thread-card ml-12 max-w-[34rem] overflow-hidden rounded-card border border-line bg-paper/70 shadow-soft"
      >
        <header className="flex items-start gap-3 px-4 py-3">
          <span
            className={clsx(
              'mt-0.5 shrink-0',
              finished ? 'text-green' : stalled ? 'text-amber' : 'text-blue',
            )}
          >
            {finished ? (
              <CheckCircle size={20} weight="fill" />
            ) : stalled ? (
              <Warning size={20} weight="fill" />
            ) : (
              <ArrowClockwise size={20} weight="bold" className={busy ? 'animate-spin' : undefined} />
            )}
          </span>
          <div className="min-w-0 flex-1">
            <p className="text-[14px] font-medium text-ink">{title}</p>
            {(feed?.headline || inline.headline) && (
              <p className="mt-0.5 text-2xs text-ink-soft">{feed?.headline || inline.headline}</p>
            )}
          </div>
          {overall != null && (
            <span className="shrink-0 text-[13px] font-semibold tabular-nums text-ink">
              {Math.round(overall)}%
            </span>
          )}
        </header>

        {truth && (
          <p
            data-testid="job-liveness"
            data-tone={truth.tone}
            className={clsx('px-4 pb-1.5 text-2xs font-medium', TONE[truth.tone])}
          >
            <span
              aria-hidden
              className={clsx(
                'mr-1.5 inline-block h-1.5 w-1.5 rounded-full align-middle',
                truth.tone === 'green' ? 'bg-green' : truth.tone === 'amber' ? 'bg-amber' : truth.tone === 'red' ? 'bg-red' : 'bg-ink-muted',
              )}
            />
            {truth.text}
            {overall != null && !finished && (
              <span className="ml-1 font-normal text-ink-muted">· bars move on milestones</span>
            )}
          </p>
        )}

        {overall != null && (
          <div className="px-4">
            <div
              role="progressbar"
              aria-valuenow={Math.round(overall)}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-label={`${title} overall`}
              className="h-1.5 w-full overflow-hidden rounded-pill bg-bubble"
            >
              <div
                className={clsx(
                  'h-full rounded-pill transition-[width] duration-500',
                  finished ? 'bg-green' : stalled ? 'bg-amber' : 'bg-blue',
                )}
                style={{ width: `${overall}%` }}
              />
            </div>
          </div>
        )}

        <div className="mt-2 flex flex-col gap-1 px-2 pb-1">
          {stages.map((s, i) => {
            const key = String(s.key ?? s.label ?? i)
            const detail = Array.isArray(s.detail) ? s.detail.map(String) : []
            const state = (s.state ?? 'running').toLowerCase()
            const done = Number(s.done) || 0
            const total = Number(s.total) || 0
            const pct = total > 0 ? Math.min(100, (done / total) * 100) : state === 'done' ? 100 : 0
            const shown = stalled && state === 'running' ? 'stalled' : state
            const isOpen = !!open[key]
            return (
              <div key={key} className="rounded-lg px-2 py-1.5 transition-colors hover:bg-bubble/60">
                <button
                  type="button"
                  disabled={!detail.length && !s.note}
                  onClick={() => setOpen(o => ({ ...o, [key]: !o[key] }))}
                  aria-expanded={isOpen}
                  className="flex w-full items-center gap-2 bg-transparent text-left disabled:cursor-default"
                >
                  <span className="min-w-0 flex-1 truncate text-[13px] text-ink">{s.label ?? key}</span>
                  {s.eta && state === 'running' && (
                    <span className="shrink-0 text-2xs tabular-nums text-ink-muted">{s.eta}</span>
                  )}
                  <span className="shrink-0 text-2xs tabular-nums text-ink-soft">
                    {total > 0 ? `${done}/${total}` : shown}
                  </span>
                  {shown === 'failed' && <XCircle size={13} weight="fill" className="shrink-0 text-red" />}
                  {shown === 'done' && <CheckCircle size={13} weight="fill" className="shrink-0 text-green" />}
                  {shown === 'stalled' && <Warning size={13} weight="fill" className="shrink-0 text-amber" />}
                </button>
                <div className="mt-1 h-1 w-full overflow-hidden rounded-pill bg-bubble">
                  <div
                    className={clsx('h-full rounded-pill transition-[width] duration-500', BAR[shown] ?? 'bg-blue')}
                    style={{ width: `${pct}%` }}
                  />
                </div>
                {isOpen && (
                  <div className="mt-1.5 flex flex-col gap-0.5 border-l-2 border-line pl-2">
                    {s.note && <p className="text-2xs text-ink-soft">{s.note}</p>}
                    {detail.map((d, j) => (
                      <p key={j} className="font-mono text-2xs leading-relaxed text-ink-muted">
                        {d}
                      </p>
                    ))}
                  </div>
                )}
              </div>
            )
          })}
        </div>

        {!!feed?.stats?.length && (
          <div className="flex flex-wrap gap-x-4 gap-y-1 border-t border-line px-4 py-2">
            {feed.stats.map((st, i) => (
              <span key={i} className="text-2xs text-ink-soft">
                {st.label}{' '}
                <span className="font-semibold tabular-nums text-ink">{String(st.value ?? '')}</span>
              </span>
            ))}
          </div>
        )}

        <footer className="flex min-w-0 flex-wrap items-center gap-2 border-t border-line bg-canvas/40 px-4 py-2">
          <span className="min-w-0 flex-1 break-words text-2xs text-ink-muted">
            {stalled ? (
              <span className="font-medium text-amber">
                Stalled — no update in {age != null ? fmtAge(age) : 'a while'}. The job may have died.
              </span>
            ) : err ? (
              <span className="text-amber">Feed unreachable ({err}); showing the last numbers.</span>
            ) : refreshing ? (
              'Refreshing…'
            ) : feed?.error ? (
              <span className="text-amber">{String(feed.error)}</span>
            ) : age != null ? (
              `Updated ${fmtAge(age)}`
            ) : finished ? (
              'Finished'
            ) : (
              'Waiting for the first update'
            )}
          </span>
          {!finished && (
            <button
              type="button"
              onClick={() => setLive(v => !v)}
              aria-label={live ? 'Pause auto-refresh' : 'Resume auto-refresh'}
              className="shrink-0 whitespace-nowrap rounded-pill bg-bubble px-3 py-1 text-2xs font-medium text-ink-soft transition-colors hover:text-ink"
            >
              {live ? <Pause size={12} weight="fill" className="inline" /> : <Play size={12} weight="fill" className="inline" />}
              <span className="ml-1">{live ? 'Pause' : 'Resume'}</span>
            </button>
          )}
          <button
            type="button"
            onClick={() => load()}
            disabled={busy || !src}
            className="shrink-0 whitespace-nowrap rounded-pill bg-bubble px-3 py-1 text-2xs font-medium text-ink-soft transition-colors hover:text-ink disabled:opacity-50"
          >
            Refresh
          </button>
        </footer>
      </article>
    </div>
  )
}
