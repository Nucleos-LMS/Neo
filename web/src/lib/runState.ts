/**
 * LIVE, FINISHED OR DEAD — for a recorded browser run, asked of the SERVER.
 *
 * A finished run once looked live: the card said "Recorded" (which reads as
 * "recording") over a full scrub bar, with no time on it.
 *
 * The manifest's own `live` flag is written by the recorder, so a killed
 * recorder stays "live" forever. `GET /api/tasks/<n>/browser-runs/<run>/state`
 * answers from the manifest AND /proc (neo/domain/browser_run_state.py):
 *   live     — recorder process alive, writing
 *   idle     — recorder alive, nothing new for 5+ min (open, waiting)
 *   finished — clean finish(), with ended_at (+ outcome done|failed)
 *   died     — recorder process gone without finish(), at its last write
 *   stale    — can't check the process (old manifest), no write for 60s+
 *
 * One poll per run is SHARED by every view of it (the thread card and its
 * pinned copy + the pin header chip), so pinning a card adds no traffic.
 */
import { useCallback, useSyncExternalStore } from 'react'
import { startPoll, type PollHandle } from './poll'

export type RunStateName = 'live' | 'idle' | 'finished' | 'died' | 'stale' | 'unknown'

export type RunState = {
  run: string
  state: RunStateName
  outcome?: string | null
  error?: string | null
  recorder_alive?: boolean | null
  frames?: number
  started_at?: number | null
  last_frame_at?: number | null
  last_activity_at?: number | null
  age_secs?: number | null
  ended_at?: number | null
  duration_ms?: number
  now?: number
}

export type RunSnap = {
  st: RunState | null
  /** Client clock when `st` arrived: ages tick forward from here, so a
   *  viewer's skewed clock never changes the verdict. */
  receivedAt: number
  /** The server has no state for this run (no manifest yet / old server). */
  missing: boolean
}

const POLL_MS = 3000
/** A finished/died run can be RESUMED by the next step of a sequence (same
 *  run id). Keep checking, slowly, while that is plausible. */
const RESUME_WINDOW_MS = 15 * 60_000
const TERMINAL_EVERY = 5 // ticks: 15s
const MAX_MISSING = 20

type Entry = {
  snap: RunSnap
  subs: Set<() => void>
  handle: PollHandle | null
  ticks: number
  misses: number
}

const EMPTY: RunSnap = { st: null, receivedAt: 0, missing: false }
const entries = new Map<string, Entry>()

export function runStateUrl(task: number | string, run: string): string {
  return `/api/tasks/${task}/browser-runs/${encodeURIComponent(run)}/state`
}

function isTerminal(s: RunState | null): boolean {
  return Boolean(s && (s.state === 'finished' || s.state === 'died'))
}

function start(key: string, task: number | string, run: string, e: Entry) {
  const publish = (snap: RunSnap) => {
    e.snap = snap
    e.subs.forEach(f => f())
  }
  e.handle = startPoll(
    async signal => {
      e.ticks += 1
      const cur = e.snap.st
      if (isTerminal(cur)) {
        const last = cur?.ended_at ?? cur?.last_activity_at ?? 0
        if (Date.now() - last > RESUME_WINDOW_MS) {
          e.handle?.stop()
          return
        }
        if (e.ticks % TERMINAL_EVERY !== 0) return
      }
      const res = await fetch(runStateUrl(task, run), { credentials: 'include', signal })
      if (res.status === 404) {
        e.misses += 1
        if (e.misses >= MAX_MISSING) e.handle?.stop()
        if (!e.snap.st) publish({ st: null, receivedAt: Date.now(), missing: true })
        return
      }
      if (!res.ok) throw new Error(`run state ${res.status}`)
      const st = (await res.json()) as RunState
      e.misses = 0
      if (entries.get(key) === e) publish({ st, receivedAt: Date.now(), missing: false })
    },
    { intervalMs: POLL_MS },
  )
}

export function subscribeRunState(
  task: number | string,
  run: string,
  cb: () => void,
): () => void {
  const key = `${task}:${run}`
  let e = entries.get(key)
  if (!e) {
    e = { snap: EMPTY, subs: new Set(), handle: null, ticks: 0, misses: 0 }
    entries.set(key, e)
    start(key, task, run, e)
  }
  const entry = e
  entry.subs.add(cb)
  return () => {
    entry.subs.delete(cb)
    if (entry.subs.size === 0) {
      entry.handle?.stop()
      if (entries.get(key) === entry) entries.delete(key)
    }
  }
}

/** Test seam. */
export function _resetRunStates(): void {
  entries.forEach(e => e.handle?.stop())
  entries.clear()
}

export function useBrowserRunState(task: number | string, run: string): RunSnap {
  // Stable per run: a new subscribe function each render would unsubscribe
  // (stopping the shared poll) and start a fresh one on every render.
  const subscribe = useCallback(
    (cb: () => void) => (run ? subscribeRunState(task, run, cb) : () => {}),
    [task, run],
  )
  const get = useCallback(
    () => (run ? entries.get(`${task}:${run}`)?.snap ?? EMPTY : EMPTY),
    [task, run],
  )
  return useSyncExternalStore(subscribe, get, () => EMPTY)
}

// -- what the chip says ---------------------------------------------------------

export type Tone = 'live' | 'idle' | 'done' | 'failed' | 'dead' | 'unknown'

export type StateView = {
  tone: Tone
  /** Full line for the card itself. */
  text: string
  /** Compact chip for the pin header / card pill. */
  short: string
}

/** Viewer-local clock time, e.g. "9:32 AM". */
export function clockTime(ms: number | null | undefined): string {
  if (!ms) return '—'
  return new Date(ms).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })
}

export function fmtReplay(ms: number): string {
  const s = Math.floor(Math.max(0, ms) / 1000)
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

export function fmtAgo(secs: number): string {
  const s = Math.max(0, Math.round(secs))
  if (s < 60) return `${s}s ago`
  if (s < 3600) return `${Math.floor(s / 60)}m ago`
  return `${(s / 3600).toFixed(1)}h ago`
}

function fmtFor(secs: number): string {
  const m = Math.max(1, Math.floor(secs / 60))
  return m < 60 ? `${m} min` : `${(m / 60).toFixed(1)} h`
}

export function runStateView(st: RunState, receivedAt: number, now: number): StateView {
  const drift = Math.max(0, (now - receivedAt) / 1000)
  const age = st.age_secs == null ? null : st.age_secs + drift
  switch (st.state) {
    case 'live':
      return {
        tone: 'live',
        text: `LIVE · frame ${st.frames ?? 0} · updated ${age == null ? 'now' : fmtAgo(age)}`,
        short: 'Live',
      }
    case 'idle':
      return {
        tone: 'idle',
        text: `Open · no new frames for ${fmtFor(age ?? 0)}`,
        short: `Idle ${fmtFor(age ?? 0)}`,
      }
    case 'finished': {
      const failed = st.outcome === 'failed'
      const word = failed ? 'Failed' : 'Finished'
      return {
        tone: failed ? 'failed' : 'done',
        text: `${word} ${clockTime(st.ended_at)} · ${fmtReplay(st.duration_ms ?? 0)} replay`,
        short: `${word} ${clockTime(st.ended_at)}`,
      }
    }
    case 'died':
      return {
        tone: 'dead',
        text: `Recording stopped unexpectedly at ${clockTime(st.ended_at)}`,
        short: `Stopped ${clockTime(st.ended_at)}`,
      }
    case 'stale':
      return {
        tone: 'idle',
        text: `No update since ${clockTime(st.last_activity_at)}`,
        short: `No update since ${clockTime(st.last_activity_at)}`,
      }
    default:
      return { tone: 'unknown', text: 'Status unknown', short: 'Unknown' }
  }
}
