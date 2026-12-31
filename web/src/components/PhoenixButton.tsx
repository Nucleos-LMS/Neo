import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import clsx from 'clsx'
import {
  getPhoenixHealth, getPhoenixJob, startPhoenixJob,
  type PhoenixHealth, type PhoenixJob, type PhoenixResult, type PhoenixStage,
} from '../lib/api'
import { ANCHORS, FULL, SMALL } from './phoenixGeometry'

/** The phoenix mark: an original crimson-and-molten-gold firebird, wings
 *  raised, primaries layered and burning at the tips, a crest of flame and a
 *  long sweeping tail. Deliberately NOT the Neo mascot.
 *
 *  Two drawings share one 128-unit viewBox:
 *   - 'full' (28px and up): every feather, flame tongues, rim light, a glow.
 *   - 'simple' (under 28px): a bold silhouette that still reads as a bird at
 *     14px (fine strokes and filters turn to mud that small).
 *  The wing/tail groups carry phx-wl / phx-wr / phx-tl / phx-fx classes so the
 *  overlay can beat the wings; outside the overlay nothing animates them. */
export function PhoenixMark({ size = 18, className, idSuffix = 'b', variant }: {
  size?: number
  className?: string
  /** Gradient ids must be unique per document when several marks render. */
  idSuffix?: string
  /** Defaults by size: 'simple' under 28px, 'full' from 28px. */
  variant?: 'full' | 'simple'
}) {
  const v = variant ?? (size < 28 ? 'simple' : 'full')
  const id = (k: string) => `phx-${k}-${idSuffix}`
  const url = (k: string) => `url(#${id(k)})`
  const mirror = 'translate(128 0) scale(-1 1)'
  const paths = (ds: readonly string[]) => ds.map((d, i) => <path key={i} d={d} />)
  if (v === 'simple') {
    const [scx, scy] = SMALL.center
    return (
      <svg viewBox="0 0 128 128" width={size} height={size} className={className}
        aria-hidden="true" data-phoenix-mark="" data-phoenix-variant="simple">
        <defs>
          <radialGradient id={id('s')} gradientUnits="userSpaceOnUse" cx={scx} cy={scy} r="66">
            <stop offset="0" stopColor="#b91c1c" />
            <stop offset="0.38" stopColor="#dc2626" />
            <stop offset="0.66" stopColor="#f97316" />
            <stop offset="1" stopColor="#f59e0b" />
          </radialGradient>
          <linearGradient id={id('sb')} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="#f59e0b" />
            <stop offset="0.45" stopColor="#ea580c" />
            <stop offset="1" stopColor="#b91c1c" />
          </linearGradient>
        </defs>
        <g fill={url('s')}>
          <g className="phx-tl">{paths(SMALL.tail)}</g>
          <g className="phx-wl">{paths(SMALL.wing)}</g>
          <g className="phx-wr"><g transform={mirror}>{paths(SMALL.wing)}</g></g>
        </g>
        <g fill={url('sb')}>
          {paths(SMALL.crest)}
          <path d={SMALL.body} />
          <path d={SMALL.neck} />
          <path d={SMALL.head} />
        </g>
        <path d={SMALL.beak} fill="#92400e" />
      </svg>
    )
  }
  const [cx, cy] = ANCHORS.center
  const k = ANCHORS.scale
  const [hx, hy] = ANCHORS.head
  const [ex, ey] = ANCHORS.eye
  const [tx, ty] = ANCHORS.tailRoot
  const pivot = (p: readonly [number, number]) => ({ transformOrigin: `${p[0]}px ${p[1]}px` })
  const wing = (
    <>
      <g fill={url('sec')} stroke="#5f0b0b" strokeOpacity="0.5" strokeWidth="0.45">{paths(FULL.secondaries)}</g>
      <g className="phx-fx" fill={url('flame')}>
        {paths(FULL.secondaryFlames)}
        {paths(FULL.primaryFlames)}
      </g>
      <g fill={url('fire')} stroke="#7f1d1d" strokeOpacity="0.55" strokeWidth="0.45">{paths(FULL.primaries)}</g>
      <g fill="#fde68a" fillOpacity="0.55">{paths(FULL.shafts)}</g>
      <g fill={url('cov')} stroke="#fcd34d" strokeOpacity="0.55" strokeWidth="0.45">{paths(FULL.covertRow)}</g>
      <g fill={url('cov')} stroke="#fde68a" strokeOpacity="0.85" strokeWidth="0.6">{paths(FULL.coverts)}</g>
    </>
  )
  return (
    <svg viewBox="0 0 128 128" width={size} height={size} className={className}
      aria-hidden="true" data-phoenix-mark="" data-phoenix-variant="full">
      <defs>
        <radialGradient id={id('fire')} gradientUnits="userSpaceOnUse" cx={cx} cy={cy} r={62 * k}>
          <stop offset="0" stopColor="#7f1d1d" />
          <stop offset="0.3" stopColor="#b91c1c" />
          <stop offset="0.46" stopColor="#dc2626" />
          <stop offset="0.6" stopColor="#f97316" />
          <stop offset="0.8" stopColor="#f59e0b" />
          <stop offset="0.93" stopColor="#fbbf24" />
          <stop offset="1" stopColor="#fde68a" />
        </radialGradient>
        <radialGradient id={id('sec')} gradientUnits="userSpaceOnUse" cx={cx} cy={cy} r={56 * k}>
          <stop offset="0" stopColor="#450a0a" />
          <stop offset="0.4" stopColor="#991b1b" />
          <stop offset="0.66" stopColor="#dc2626" />
          <stop offset="0.9" stopColor="#f97316" />
          <stop offset="1" stopColor="#fbbf24" />
        </radialGradient>
        <radialGradient id={id('flame')} gradientUnits="userSpaceOnUse" cx={cx} cy={cy} r={74 * k}>
          <stop offset="0.3" stopColor="#ea580c" />
          <stop offset="0.55" stopColor="#f97316" />
          <stop offset="0.78" stopColor="#fbbf24" />
          <stop offset="1" stopColor="#fef3c7" />
        </radialGradient>
        <linearGradient id={id('cov')} x1="0" y1="0" x2="0.3" y2="1">
          <stop offset="0" stopColor="#fbbf24" />
          <stop offset="0.35" stopColor="#f97316" />
          <stop offset="1" stopColor="#b91c1c" />
        </linearGradient>
        <linearGradient id={id('body')} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0" stopColor="#fcd34d" />
          <stop offset="0.25" stopColor="#f59e0b" />
          <stop offset="0.5" stopColor="#ea580c" />
          <stop offset="0.78" stopColor="#dc2626" />
          <stop offset="1" stopColor="#991b1b" />
        </linearGradient>
        <radialGradient id={id('tail')} gradientUnits="userSpaceOnUse" cx={tx} cy={ty} r={64 * k}>
          <stop offset="0" stopColor="#991b1b" />
          <stop offset="0.3" stopColor="#dc2626" />
          <stop offset="0.6" stopColor="#f97316" />
          <stop offset="0.85" stopColor="#fbbf24" />
          <stop offset="1" stopColor="#fde68a" />
        </radialGradient>
        <radialGradient id={id('head')} gradientUnits="userSpaceOnUse" cx={hx} cy={hy} r={9 * k}>
          <stop offset="0" stopColor="#fff7d6" />
          <stop offset="0.45" stopColor="#fbbf24" />
          <stop offset="1" stopColor="#ea580c" />
        </radialGradient>
        <radialGradient id={id('eye')}>
          <stop offset="0" stopColor="#fffbeb" stopOpacity="1" />
          <stop offset="0.4" stopColor="#fde68a" stopOpacity="0.9" />
          <stop offset="1" stopColor="#f59e0b" stopOpacity="0" />
        </radialGradient>
        <filter id={id('glow')} x="-15%" y="-15%" width="130%" height="130%">
          <feGaussianBlur in="SourceGraphic" stdDeviation="1.6" result="b" />
          <feColorMatrix in="b" type="matrix"
            values="1 0 0 0 0.1  0 1 0 0 0.04  0 0 1 0 0  0 0 0 0.7 0" result="g" />
          <feMerge><feMergeNode in="g" /><feMergeNode in="SourceGraphic" /></feMerge>
        </filter>
      </defs>
      <g filter={url('glow')}>
        <g className="phx-tl" style={pivot(ANCHORS.tailRoot)}>
          <g fill={url('flame')} className="phx-fx">{paths(FULL.tailFlames)}</g>
          <g fill={url('tail')} stroke="#5f0b0b" strokeOpacity="0.45" strokeWidth="0.45">{paths(FULL.tail)}</g>
          <g fill="#fde68a" fillOpacity="0.45">{paths(FULL.tailVeins)}</g>
        </g>
        <g className="phx-wl" style={pivot(ANCHORS.shoulderL)}>{wing}</g>
        <g className="phx-wr" style={pivot(ANCHORS.shoulderR)}><g transform={mirror}>{wing}</g></g>
        <g className="phx-fx" fill={url('flame')}>{paths(FULL.crest)}</g>
        <g fill={url('body')}>
          <path d={FULL.body} />
          <path d={FULL.neck} />
        </g>
        <path d={FULL.chest} fill="#fde68a" fillOpacity="0.32" />
        <path d={FULL.head} fill={url('head')} />
        <path d={FULL.beak} fill="#b45309" stroke="#78350f" strokeWidth="0.45" />
        <circle cx={ex} cy={ey} r={3.4 * k} fill={url('eye')} />
        <circle cx={ex} cy={ey} r={1.2 * k} fill="#fffbeb" />
      </g>
    </svg>
  )
}

const prefersReducedMotion = () =>
  typeof window !== 'undefined' &&
  !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches

/** The server's real steps (neo/web/phoenix.py STAGES). Shown before the
 *  first poll answers; the server's own list replaces it. */
const DEFAULT_STAGES: PhoenixStage[] = [
  { key: 'read', label: 'Reading the thread' },
  { key: 'postmortem', label: 'Writing the post-mortem' },
  { key: 'carry', label: 'Carrying notes, reminders and fixes' },
  { key: 'start', label: 'Starting the new thread' },
]
/** Typical seconds per stage — only used to ease the bar WITHIN the stage
 *  the server says it is in; it never moves past that stage's slot. */
const STAGE_EXPECT_S: Record<string, number> = { read: 3, postmortem: 4, carry: 0.8, start: 0.8 }

export interface PhoenixProgress {
  stages: PhoenixStage[]
  /** Key of the stage the server is in right now. */
  current: string
  done: string[]
  /** Everything finished: the successor exists. */
  finished: boolean
}

/** Full-screen "burst into flame and rise", then a living wait that reports
 *  the server's REAL stage, then a flight out as we navigate. CSS only. */
export function PhoenixRise({ reduced, progress }: { reduced: boolean; progress?: PhoenixProgress }) {
  const prog: PhoenixProgress = progress ?? { stages: DEFAULT_STAGES, current: 'read', done: [], finished: false }
  const [t0] = useState(() => Date.now())
  const [now, setNow] = useState(() => Date.now())
  const [stageSince, setStageSince] = useState<{ key: string; at: number }>(() => ({ key: prog.current, at: Date.now() }))
  const [phase, setPhase] = useState<'rise' | 'wait'>(reduced ? 'wait' : 'rise')
  useEffect(() => {
    const iv = window.setInterval(() => setNow(Date.now()), reduced ? 500 : 120)
    const t = window.setTimeout(() => setPhase('wait'), RISE_MS)
    return () => { window.clearInterval(iv); window.clearTimeout(t) }
  }, [reduced])
  if (stageSince.key !== prog.current) setStageSince({ key: prog.current, at: Date.now() })

  const n = Math.max(prog.stages.length, 1)
  const idx = Math.max(0, prog.stages.findIndex((s) => s.key === prog.current))
  const inStage = Math.max(0, (now - stageSince.at) / 1000)
  const expect = STAGE_EXPECT_S[prog.current] ?? 2
  // Within the current stage, ease toward 85% of its slot and stop there:
  // the bar can only pass a stage boundary when the server says so.
  const frac = prog.finished ? 1 : Math.min(1, (idx + 0.85 * (1 - Math.exp(-inStage / expect))) / n)
  const secs = Math.floor((now - t0) / 1000)
  const label = prog.finished
    ? 'Reborn. Opening the new thread…'
    : `${prog.stages[idx]?.label ?? 'Rising from the ashes'}…`

  const burst = useMemo(
    () =>
      Array.from({ length: reduced ? 0 : 34 }, (_, i) => ({
        left: 50 + (Math.abs(Math.sin(i * 12.9898) * 43758.5453 % 1) - 0.5) * 30,
        delay: 0.18 + (i % 9) * 0.05,
        dur: 1.1 + ((i * 7) % 5) * 0.14,
        drift: ((i * 37) % 31) - 15,
        size: 2 + (i % 4),
      })),
    [reduced],
  )
  const drifting = useMemo(
    () =>
      Array.from({ length: reduced ? 0 : 18 }, (_, i) => ({
        left: 50 + (Math.abs(Math.sin(i * 78.233) * 12543.17 % 1) - 0.5) * 44,
        delay: -((i * 0.37) % 4.2),
        dur: 3.4 + ((i * 5) % 7) * 0.3,
        drift: ((i * 23) % 17) - 8,
        size: 2 + (i % 3),
      })),
    [reduced],
  )
  return createPortal(
    <div
      className={clsx('phx-overlay', reduced && 'phx-reduced')}
      role="status"
      aria-live="polite"
      data-phoenix-overlay=""
      data-phoenix-phase={prog.finished ? 'done' : phase}
      data-phoenix-stage={prog.current}
    >
      {!reduced && <div className="phx-flash" />}
      <div className="phx-glow" />
      {!reduced && <div className="phx-trail" />}
      <div className="phx-flames">
        {!reduced && [0, 1, 2, 3, 4].map((i) => <span key={i} className={`phx-flame phx-flame-${i}`} />)}
      </div>
      {!reduced && <div className="phx-pyre" />}
      {burst.map((e, i) => (
        <span
          key={`b${i}`}
          className="phx-ember"
          style={{
            left: `${e.left}%`,
            width: e.size,
            height: e.size,
            animationDelay: `${e.delay}s`,
            animationDuration: `${e.dur}s`,
            ['--phx-drift' as string]: `${e.drift}vw`,
          }}
        />
      ))}
      {drifting.map((e, i) => (
        <span
          key={`d${i}`}
          className="phx-ember phx-ember-drift"
          style={{
            left: `${e.left}%`,
            width: e.size,
            height: e.size,
            animationDelay: `${e.delay}s`,
            animationDuration: `${e.dur}s`,
            ['--phx-drift' as string]: `${e.drift}vw`,
          }}
        />
      ))}
      <div className="phx-bird">
        <div className="phx-hover">
          <PhoenixMark size={260} idSuffix="rise" variant="full" className="phx-bird-mark" />
        </div>
      </div>
      <div className="phx-panel">
        <p className="phx-caption">{label}</p>
        <div
          className="phx-bar"
          role="progressbar"
          aria-label="Phoenix progress"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.round(frac * 100)}
          data-phoenix-progress={Math.round(frac * 100)}
        >
          <div className="phx-bar-fill" style={{ width: `${(frac * 100).toFixed(1)}%` }} />
        </div>
        <ol className="phx-stages">
          {prog.stages.map((s, i) => {
            const st = prog.finished || prog.done.includes(s.key) ? 'done' : i === idx ? 'active' : 'todo'
            return (
              <li key={s.key} className={`phx-stage phx-stage-${st}`} data-phoenix-stage-state={st}>
                <span className="phx-stage-icon" aria-hidden="true">
                  {st === 'done' ? (
                    <svg viewBox="0 0 16 16" width="14" height="14"><path d="M3.5 8.5l3 3 6-7" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" /></svg>
                  ) : <span className="phx-stage-dot" />}
                </span>
                <span className="phx-stage-label">{s.label}</span>
                {st === 'done' && <span className="sr-only"> (done)</span>}
              </li>
            )
          })}
        </ol>
        <p className="phx-elapsed">{secs}s</p>
      </div>
    </div>,
    document.body,
  )
}

const RISE_MS = 1800
/** How long the finished checklist + the flight out show before navigating. */
const FINALE_MS = 900
const POLL_MS = 450
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

/** The Phoenix button in a thread header. Manual, always available to the
 *  owner/super admin; glows when the thread's health score is poor. One tap →
 *  confirm → rise, then a live checklist of the server's REAL stages (async
 *  job + poll) while it writes the post-mortem and mints the successor →
 *  navigate there. */
export function PhoenixButton({ taskNumber, onPhoenixed }: {
  taskNumber: number
  onPhoenixed: (newTask: number) => void
}) {
  const [health, setHealth] = useState<PhoenixHealth | null>(null)
  const [confirming, setConfirming] = useState(false)
  const [rising, setRising] = useState(false)
  const [progress, setProgress] = useState<PhoenixProgress | undefined>()
  const [error, setError] = useState('')
  const alive = useRef(true)
  useEffect(() => () => { alive.current = false }, [])

  useEffect(() => {
    let alive = true
    setHealth(null)
    getPhoenixHealth(taskNumber).then((h) => alive && setHealth(h)).catch(() => {})
    return () => { alive = false }
  }, [taskNumber])

  if (!health) return null
  if (health.successor) {
    const n = health.successor.task_number
    return (
      <button
        type="button"
        data-phoenix-successor={n}
        onClick={() => onPhoenixed(n)}
        title={`This thread was Phoenixed into #${n}`}
        className="flex h-9 shrink-0 items-center gap-1 rounded-pill px-2 text-[12px] font-medium text-orange hover:bg-orange/10 sm:h-6"
      >
        <PhoenixMark size={14} idSuffix="succ" /> #{n}
      </button>
    )
  }
  if (!health.can_phoenix) return null

  const tip =
    `Phoenix — restart this thread from its ashes. Health ${health.score}/100` +
    (health.reasons.length ? `: ${health.reasons.join(', ')}` : '') +
    (health.parent ? ` · reborn from #${health.parent.task_number} (gen ${health.parent.generation})` : '')

  const go = async () => {
    setConfirming(false)
    setError('')
    const reduced = prefersReducedMotion()
    setProgress(undefined)
    setRising(true)
    const minWait = sleep(reduced ? 400 : RISE_MS)
    const show = (j: PhoenixJob) => alive.current && setProgress({
      stages: j.stages?.length ? j.stages : DEFAULT_STAGES,
      current: j.stage,
      done: j.done ?? [],
      finished: j.state === 'done',
    })
    try {
      const started = await startPhoenixJob(taskNumber)
      let res: PhoenixResult | undefined
      if ('job' in started && started.job) {
        // Poll the REAL stage. A blip or two is tolerated; a lost job (404,
        // e.g. a restart) or repeated failures surface as the error toast.
        let job: PhoenixJob = started
        let misses = 0
        show(job)
        while (job.state === 'running') {
          await sleep(POLL_MS)
          if (!alive.current) return
          try {
            job = await getPhoenixJob(taskNumber, job.job)
            misses = 0
            show(job)
          } catch (e) {
            const status = (e as { status?: number })?.status
            if (status === 404 || ++misses >= 4) throw e
          }
        }
        if (job.state === 'error') {
          throw new Error(job.error?.detail || 'Phoenix failed.')
        }
        res = job.result
      } else {
        res = started as PhoenixResult // a server without async jobs
      }
      await minWait
      if (res?.new_task) {
        if (alive.current) {
          setProgress((p) => ({ ...(p ?? { stages: DEFAULT_STAGES, current: 'start', done: [] }), finished: true }))
        }
        await sleep(reduced ? 250 : FINALE_MS)
        onPhoenixed(res.new_task)
      } else {
        setError('Phoenix did not return a new thread.')
      }
    } catch (e) {
      setError((e as Error)?.message || 'Phoenix failed.')
    } finally {
      if (alive.current) {
        setRising(false)
        setProgress(undefined)
      }
    }
  }

  return (
    <>
      <button
        type="button"
        onClick={() => setConfirming(true)}
        aria-label={`Phoenix this thread (health ${health.score} of 100)`}
        title={tip}
        data-phoenix-button=""
        data-phoenix-score={health.score}
        className={clsx(
          'flex h-9 w-9 shrink-0 items-center justify-center rounded-pill transition-colors hover:bg-orange/10 sm:h-6 sm:w-6',
          health.poor && 'phx-btn-poor',
        )}
      >
        <PhoenixMark size={18} />
      </button>
      {confirming && createPortal(
        <div className="phx-confirm-backdrop" onClick={() => setConfirming(false)}>
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="phx-confirm-title"
            className="phx-confirm"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center gap-2">
              <PhoenixMark size={28} idSuffix="confirm" />
              <h2 id="phx-confirm-title" className="text-[16px] font-semibold text-ink">
                Phoenix this thread?
              </h2>
            </div>
            <p className="mt-2 text-[13px] text-ink-soft">
              Neo writes a post-mortem (what upset you, what you liked), starts a
              fresh thread carrying the notes, reminders and fixes, and works the
              top problem first. <b>This thread is retired.</b>
            </p>
            <p className="mt-1 text-[12px] text-ink-muted">
              Health {health.score}/100{health.reasons.length ? ` — ${health.reasons.join(', ')}` : ''}
            </p>
            <div className="mt-3 flex justify-end gap-2">
              <button type="button" className="rounded-pill px-3 py-1.5 text-[13px] text-ink-soft hover:bg-black/5"
                onClick={() => setConfirming(false)}>Cancel</button>
              <button type="button" data-phoenix-confirm=""
                className="phx-cta rounded-pill px-3 py-1.5 text-[13px] font-semibold text-white shadow"
                onClick={go}>Phoenix it</button>
            </div>
          </div>
        </div>,
        document.body,
      )}
      {rising && <PhoenixRise reduced={prefersReducedMotion()} progress={progress} />}
      {error && createPortal(
        <div className="phx-toast" role="alert" onClick={() => setError('')}>{error}</div>,
        document.body,
      )}
    </>
  )
}
