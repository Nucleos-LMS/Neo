/**
 * The hands-free mic supervisor: notice within 100ms that hands-free is not
 * actually hearing you, and fix it — forever, never parking.
 *
 * Avery: hands-free must check whether it is actually listening
 * "and then restart it if it isn't. It's never allowed to stay in a failure
 * state, whatever the reason is. It doesn't lose more than 100 milliseconds."
 *
 * The previous watchdog (lib/micMonitor, removed) needed 2s of missing frames
 * to notice, tried twice, then parked on "Mic paused · tap to resume". This
 * replaces it with a state machine that is pure (injected clock, injected
 * probes, no DOM) so every guard is unit-tested:
 *
 *  - The provider calls `tick(probe)` every CHECK_EVERY_MS (50ms) from its OWN
 *    interval — not from the frame pump, so a dead pump is detectable — and
 *    immediately on every hardware event (track ended/mute, context
 *    statechange, devicechange, return to the page, a tap).
 *  - `tick` returns what the bar should say and, at most one at a time, a heal
 *    action to run. The provider runs it and reports back with `settle`.
 *  - Retries follow BACKOFF_MS (0, 50, 100, 200, 400ms) and then every
 *    BACKOFF_TAIL_MS, with NO cap. An attempt that never settles is abandoned
 *    after ATTEMPT_TIMEOUT_MS so a hung getUserMedia can't wedge it either.
 *  - The ONLY states without a heal are: hands-free off, the composer recorder
 *    owns the mic (the user's choice, lib/micOwner), and the page hidden (iOS
 *    freezes it; the return is an event, and healing starts on that tick).
 *  - When the browser refuses without a gesture (NotAllowedError, a context
 *    that won't resume), it keeps retrying AND says "tap anywhere": the next
 *    touch anywhere on the page is the gesture (the provider listens for it).
 */
import type { MicOwner } from './micOwner'
import { allZero, type MicStatus, type PauseReason } from './micState'

/** How often the provider ticks the supervisor while hands-free is on. */
export const CHECK_EVERY_MS = 50
/** The audio clock frozen this long (on a running context) = no frames.
 *  `>=`, so with 50ms ticks a freeze is seen within 100ms of happening. */
export const STALL_MS = 100
/** A brand-new context may take a moment before its clock first moves. */
export const STARTUP_MS = 1_000
/** The frame pump (VAD loop) not having run this long = it died. */
export const PUMP_STALL_MS = 150
/** Delay before attempt k of a continuing failure; after the list, every
 *  BACKOFF_TAIL_MS, forever. */
export const BACKOFF_MS = [0, 50, 100, 200, 400] as const
export const BACKOFF_TAIL_MS = 1_000
/** Healthy this long before the backoff starts again from 0 (a mic that
 *  flaps every few ms must not be hammered at 0ms forever). */
export const STEADY_MS = 1_000
/** An attempt that hasn't settled after this long is abandoned. */
export const ATTEMPT_TIMEOUT_MS = 3_000
/** Bit-exact zero samples this long = iOS's "running but fed nothing" wedge.
 *  Real rooms are never exactly zero, but a hard noise gate can be, so each
 *  zero-triggered heal doubles the limit (to ZERO_WEDGE_MAX_MS) until real
 *  audio is seen again — a gated mic in a silent room isn't rebuilt every 5s. */
export const ZERO_WEDGE_MS = 5_000
export const ZERO_WEDGE_MAX_MS = 60_000
/** A context still asleep after this many attempts needs a tap (iOS). */
export const TAP_AFTER_ATTEMPTS = 2
export const LOG_SIZE = 60

export type TrackProbe = { readyState: string; muted: boolean; enabled: boolean }

export type MicProbe = {
  /** Hands-free is on. */
  on: boolean
  owner: MicOwner | null
  hidden: boolean
  track: TrackProbe | null
  ctxState: string | null
  /** AudioContext.currentTime: advances only while audio frames flow. */
  ctxTime: number | null
  /** When the frame pump last ran (null = no pump yet). */
  pumpAt: number | null
  /** The engine is in an utterance and expects a recorder running. */
  wantsCapture: boolean
  capturing: boolean
}

export type Fault =
  | 'no-mic'
  | 'track-ended'
  | 'track-muted'
  | 'track-disabled'
  | 'ctx-closed'
  | 'ctx-interrupted'
  | 'ctx-suspended'
  | 'no-frames'
  | 'pump-stalled'
  | 'silent-zeros'
  | 'capture-stopped'

export type HealAction = 'reacquire' | 'resume-ctx' | 'enable-track' | 'restart-loop' | 'restart-capture'

export type MicView =
  | { kind: 'off' }
  | { kind: 'live' }
  | { kind: 'stopped'; why: 'recorder' | 'background' }
  | { kind: 'healing'; fault: Fault; needsTap: boolean; everLive: boolean; err: string | null }

export type HealLogEntry = {
  at: number
  event: 'fault' | 'attempt' | 'failed' | 'recovered' | 'stopped'
  fault?: Fault
  action?: HealAction
  /** recovered: ms from detection to healthy. */
  ms?: number
  attempts?: number
  err?: string
}

/** Pure: the first thing wrong, most fundamental first. */
export function findFault(
  p: MicProbe,
  s: { stalled: boolean; pumpStalled: boolean; zeros: boolean },
): Fault | null {
  const t = p.track
  if (!t) return 'no-mic'
  if (t.readyState !== 'live') return 'track-ended'
  if (t.muted) return 'track-muted'
  if (!t.enabled) return 'track-disabled'
  if (p.ctxState == null || p.ctxState === 'closed') return 'ctx-closed'
  if (p.ctxState === 'interrupted') return 'ctx-interrupted'
  if (p.ctxState !== 'running') return 'ctx-suspended'
  if (s.stalled) return 'no-frames'
  // Before zeros: a dead pump stops counting zeros, so they'd be stale.
  if (s.pumpStalled) return 'pump-stalled'
  if (s.zeros) return 'silent-zeros'
  if (p.wantsCapture && !p.capturing) return 'capture-stopped'
  return null
}

/** Pure: what to try for `fault` on the `n`th attempt (0-based) of this
 *  failure. Cheapest fix first, escalating to a full rebuild. */
export function actionFor(fault: Fault, n: number): HealAction {
  switch (fault) {
    case 'no-mic':
    case 'track-ended':
    case 'track-muted':
    case 'ctx-closed':
    case 'silent-zeros':
      return 'reacquire'
    case 'track-disabled':
      return n === 0 ? 'enable-track' : 'reacquire'
    case 'ctx-suspended':
    case 'ctx-interrupted':
      // iOS can leave a context 'interrupted' for good: a new one is the fix.
      // Alternate after two plain resumes, forever.
      return n < 2 || n % 2 === 0 ? 'resume-ctx' : 'reacquire'
    case 'no-frames':
      return n === 0 ? 'resume-ctx' : 'reacquire'
    case 'pump-stalled':
      return 'restart-loop'
    case 'capture-stopped':
      return n < 2 ? 'restart-capture' : 'reacquire'
  }
}

/** Pure: wait before attempt `k` (0-based) of a continuing failure. */
export function backoffMs(k: number): number {
  return k < BACKOFF_MS.length ? BACKOFF_MS[k] : BACKOFF_TAIL_MS
}

/** Pure: what the bar shows for a view. */
export function toMicStatus(v: MicView): MicStatus | null {
  switch (v.kind) {
    case 'off': return null
    case 'live': return { live: true }
    case 'stopped': return { live: false, reason: v.why }
  }
  let reason: PauseReason
  if (v.err === 'NotAllowedError') reason = 'denied'
  else if (!v.everLive && v.fault === 'no-mic' && !v.needsTap) reason = 'connecting'
  else reason = FAULT_REASON[v.fault]
  return { live: false, reason, healing: true, needsTap: v.needsTap }
}

const FAULT_REASON: Record<Fault, PauseReason> = {
  'no-mic': 'ended',
  'track-ended': 'ended',
  'track-muted': 'interrupted',
  'track-disabled': 'interrupted',
  'ctx-closed': 'asleep',
  'ctx-interrupted': 'interrupted',
  'ctx-suspended': 'asleep',
  'no-frames': 'no-frames',
  'pump-stalled': 'no-frames',
  'silent-zeros': 'no-frames',
  'capture-stopped': 'no-frames',
}

type Episode = { fault: Fault; since: number; attempts: number }
type Flight = { action: HealAction; startedAt: number; token: number }

export class MicSupervisor {
  /** Recent faults/attempts/recoveries, oldest first (debugging on the phone:
   *  `window.__echoMicLog`). */
  readonly log: HealLogEntry[] = []
  private ep: Episode | null = null
  private flight: Flight | null = null
  private token = 0
  /** Attempts since the mic was last steadily healthy (backoff index). */
  private fails = 0
  private nextAt = 0
  private healthySince: number | null = null
  private everLive = false
  private needsTap = false
  private lastErr: string | null = null
  private stopped = true
  // frames
  private lastCtxTime = -1
  private lastAdvanceAt = 0
  private clockStarted = false
  private resumedAt = 0
  // zeros
  private zeroSince: number | null = null
  private zeroLimit = ZERO_WEDGE_MS

  private readonly now: () => number
  private readonly report: (line: string, e: HealLogEntry) => void

  constructor(
    now: () => number,
    report: (line: string, e: HealLogEntry) => void = () => {},
  ) {
    this.now = now
    this.report = report
  }

  /** A new session. */
  reset(): void {
    this.ep = null
    this.flight = null
    this.token++
    this.fails = 0
    this.nextAt = 0
    this.healthySince = null
    this.everLive = false
    this.needsTap = false
    this.lastErr = null
    this.stopped = true
    this.zeroSince = null
    this.zeroLimit = ZERO_WEDGE_MS
    this.clockStarted = false
    this.lastCtxTime = -1
  }

  /** The provider started a mic open itself (inside the entry tap). Counted
   *  as an attempt so the supervisor doesn't start a second one alongside. */
  begin(action: HealAction = 'reacquire'): number {
    const t = this.now()
    this.flight = { action, startedAt: t, token: ++this.token }
    this.fails++
    return this.token
  }

  /** A fresh audio graph just opened: its clock starts from here. */
  opened(ctxTime: number): void {
    const t = this.now()
    this.lastCtxTime = ctxTime
    this.lastAdvanceAt = t
    this.clockStarted = false
    this.zeroSince = null
  }

  /** One analyser frame's "every sample exactly zero?" (null = don't count,
   *  e.g. while Neo talks and voice processing may duck the mic). */
  noteZeros(zero: boolean | null): void {
    if (zero === null) {
      this.zeroSince = null
      return
    }
    if (zero) this.zeroSince ??= this.now()
    else {
      this.zeroSince = null
      this.zeroLimit = ZERO_WEDGE_MS
    }
  }

  /** A user gesture: retry NOW (abandoning a hung attempt), because this is
   *  the moment the browser will grant what it refused without one. */
  gesture(): void {
    this.flight = null
    this.token++
    this.nextAt = this.now()
  }

  /** The provider finished the action it was handed. Late or superseded
   *  results (wrong token) are ignored. */
  settle(token: number, ok: boolean, err?: string): void {
    if (!this.flight || token !== this.flight.token) return
    const t = this.now()
    const f = this.flight
    this.flight = null
    this.nextAt = t + backoffMs(this.fails)
    if (!ok) {
      this.lastErr = err ?? 'failed'
      if (err === 'NotAllowedError') this.needsTap = true
      this.emit({ at: t, event: 'failed', action: f.action, fault: this.ep?.fault, err: this.lastErr })
    }
  }

  get attemptInFlight(): HealAction | null {
    return this.flight?.action ?? null
  }

  tick(p: MicProbe): { view: MicView; action: { action: HealAction; token: number } | null } {
    const t = this.now()
    const stop = (view: MicView) => {
      if (this.ep) this.emit({ at: t, event: 'stopped', fault: this.ep.fault, ms: t - this.ep.since })
      this.ep = null
      this.healthySince = null
      this.stopped = true
      return { view, action: null }
    }
    if (!p.on) {
      this.flight = null
      this.token++
      return stop({ kind: 'off' })
    }
    if (p.owner === 'recorder') return stop({ kind: 'stopped', why: 'recorder' })
    if (p.hidden) return stop({ kind: 'stopped', why: 'background' })
    if (this.stopped) {
      // Back from a stop: nothing that happened while frozen counts against
      // the clock or the pump; real faults (ended/muted/asleep) still show at once.
      this.stopped = false
      this.resumedAt = t
      this.lastAdvanceAt = t
      this.zeroSince = null
      this.nextAt = Math.min(this.nextAt, t)
    }

    // Frames: the audio clock advancing is the proof audio is flowing.
    if (p.ctxTime != null) {
      if (this.lastCtxTime < 0) {
        // First sight of this clock: a baseline, not yet proof of frames.
        this.lastCtxTime = p.ctxTime
        this.lastAdvanceAt = t
        this.clockStarted = false
      } else if (p.ctxTime > this.lastCtxTime) {
        this.lastCtxTime = p.ctxTime
        this.lastAdvanceAt = t
        this.clockStarted = true
      } else if (p.ctxTime < this.lastCtxTime) {
        // A new context we weren't told about: restart the baseline.
        this.lastCtxTime = p.ctxTime
        this.lastAdvanceAt = t
        this.clockStarted = false
      }
    } else {
      this.lastCtxTime = -1
    }
    const frozenMs = t - this.lastAdvanceAt
    const stalled = p.ctxState === 'running' && frozenMs >= (this.clockStarted ? STALL_MS : STARTUP_MS)
    const pumpStalled = p.pumpAt != null && t - Math.max(p.pumpAt, this.resumedAt) > PUMP_STALL_MS
    const zeros = this.zeroSince != null && t - this.zeroSince > this.zeroLimit

    if (this.flight && t - this.flight.startedAt > ATTEMPT_TIMEOUT_MS) {
      this.settle(this.flight.token, false, 'timeout')
    }

    const fault = findFault(p, { stalled, pumpStalled, zeros })
    if (!fault) {
      if (this.ep) {
        this.emit({ at: t, event: 'recovered', fault: this.ep.fault, ms: t - this.ep.since, attempts: this.ep.attempts })
        this.ep = null
      }
      this.needsTap = false
      this.lastErr = null
      this.everLive = true
      this.healthySince ??= t
      if (t - this.healthySince >= STEADY_MS) this.fails = 0
      return { view: { kind: 'live' }, action: null }
    }

    this.healthySince = null
    if (!this.ep) {
      this.ep = { fault, since: t, attempts: 0 }
      this.emit({ at: t, event: 'fault', fault })
    } else if (this.ep.fault !== fault) {
      this.ep.fault = fault
      this.emit({ at: t, event: 'fault', fault })
    }
    const ep = this.ep
    if ((fault === 'ctx-suspended' || fault === 'ctx-interrupted') && ep.attempts >= TAP_AFTER_ATTEMPTS) {
      this.needsTap = true
    }

    let action: { action: HealAction; token: number } | null = null
    if (!this.flight && t >= this.nextAt) {
      const a = actionFor(fault, ep.attempts)
      if (fault === 'silent-zeros') {
        this.zeroLimit = Math.min(ZERO_WEDGE_MAX_MS, this.zeroLimit * 2)
        this.zeroSince = null
      }
      ep.attempts++
      this.fails++
      this.flight = { action: a, startedAt: t, token: ++this.token }
      action = { action: a, token: this.token }
      this.emit({ at: t, event: 'attempt', fault, action: a, attempts: ep.attempts })
    }
    return {
      view: { kind: 'healing', fault, needsTap: this.needsTap, everLive: this.everLive, err: this.lastErr },
      action,
    }
  }

  private emit(e: HealLogEntry): void {
    this.log.push(e)
    if (this.log.length > LOG_SIZE) this.log.splice(0, this.log.length - LOG_SIZE)
    const bits = [e.event, e.fault, e.action, e.ms != null ? `${Math.round(e.ms)}ms` : '', e.err ?? '']
    this.report(`[mic] ${bits.filter(Boolean).join(' ')}`, e)
  }
}

/** Every sample of the analyser's current frame exactly zero? Null when the
 *  browser can't say (no float time-domain read). `buf` is reused. */
export function analyserAllZero(
  a: { fftSize: number; getFloatTimeDomainData?: (b: Float32Array<ArrayBuffer>) => void },
  hold: { buf: Float32Array<ArrayBuffer> | null },
): boolean | null {
  if (typeof a.getFloatTimeDomainData !== 'function') return null
  if (!hold.buf || hold.buf.length !== a.fftSize) hold.buf = new Float32Array(new ArrayBuffer(a.fftSize * 4))
  a.getFloatTimeDomainData(hold.buf)
  return allZero(hold.buf)
}
