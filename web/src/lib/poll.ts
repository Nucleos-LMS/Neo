/**
 * One scheduler for every UI poller that calls the API on an interval.
 *
 * Why (Exchange Online outage): the draft card polled /status
 * every 5 s with setInterval and no in-flight guard. Graph answered
 * 502/503/504 after 3-30 s per call, so each poll hung 20-80 s, the ticks
 * stacked, and one card held six requests — every connection Safari has per
 * host on HTTP/1.1. The message box then reported "Send timed out" against a
 * server answering in 20 ms. Background polling must never be able to block
 * a user action (message POST, upload, tap).
 *
 * Rules every poller gets by using this:
 *  - never overlap: a tick is skipped while the previous call is in flight;
 *  - each call is aborted after POLL_TIMEOUT_MS;
 *  - after two consecutive failures the interval backs off to POLL_BACKOFF_MS
 *    until a call succeeds;
 *  - at most POLL_MAX_IN_FLIGHT polls run at once across the whole page; a
 *    tick that finds the cap reached is deferred, not dropped.
 *
 * Pure-clock intervals (a ticking timer, a cycling status line) do not call
 * the API and do not belong here.
 */
import { useEffect, useRef } from 'react'

export const POLL_TIMEOUT_MS = 10_000
export const POLL_BACKOFF_MS = 30_000
export const POLL_MAX_IN_FLIGHT = 2
/** How long a deferred tick (cap reached) waits before trying again. */
const POLL_DEFER_MS = 1_000

export type PollOptions = {
  /** Normal interval between polls, measured from the previous completion. */
  intervalMs: number
  /** Run the first poll immediately (default true) or after one interval. */
  immediate?: boolean
  /** Per-call abort, default POLL_TIMEOUT_MS. */
  timeoutMs?: number
  /** Interval after two consecutive failures, default POLL_BACKOFF_MS. */
  backoffMs?: number
  /**
   * Interval while the page is hidden (document.hidden). When the page shows
   * again, a poll that is already due runs at once and the normal interval
   * resumes. A function is read at every reschedule, so the caller can keep
   * the fast cadence while something it must not miss is pending.
   */
  hiddenIntervalMs?: number | (() => number)
}

export type PollHandle = {
  /** Stop polling and abort a call in flight. Idempotent. */
  stop: () => void
  /** Poll now (if nothing is in flight); the normal cadence resumes after. */
  kick: () => void
}

/** A poll: does its work, honouring `signal`. Reject (or throw) on failure. */
export type PollFn = (signal: AbortSignal) => Promise<unknown> | unknown

let inFlightCount = 0

/** Test seam: how many polls are in flight page-wide right now. */
export function pollsInFlight(): number {
  return inFlightCount
}

/**
 * Start polling `fn`. Returns a handle whose `stop` is what a React effect
 * returns as its cleanup.
 */
export function startPoll(fn: PollFn, opts: PollOptions): PollHandle {
  const timeoutMs = opts.timeoutMs ?? POLL_TIMEOUT_MS
  const backoffMs = opts.backoffMs ?? POLL_BACKOFF_MS
  let stopped = false
  let inFlight: AbortController | null = null
  let timer: number | null = null
  let failures = 0
  let lastSettledAt = Date.now()
  const hiddenOpt = opts.hiddenIntervalMs
  const pageHidden = () => typeof document !== 'undefined' && document.hidden === true
  const nextInterval = () => {
    if (hiddenOpt !== undefined && pageHidden()) {
      return typeof hiddenOpt === 'function' ? hiddenOpt() : hiddenOpt
    }
    return opts.intervalMs
  }

  const clearTimer = () => {
    if (timer !== null) {
      window.clearTimeout(timer)
      timer = null
    }
  }

  const schedule = (ms: number) => {
    if (stopped) return
    clearTimer()
    timer = window.setTimeout(run, ms)
  }

  const run = () => {
    timer = null
    if (stopped) return
    if (inFlight) return // the next schedule happens when it settles
    if (inFlightCount >= POLL_MAX_IN_FLIGHT) {
      schedule(POLL_DEFER_MS)
      return
    }
    const ctrl = new AbortController()
    inFlight = ctrl
    inFlightCount += 1
    let settled = false
    const settle = (ok: boolean) => {
      if (settled) return
      settled = true
      inFlightCount = Math.max(0, inFlightCount - 1)
      if (inFlight === ctrl) inFlight = null
      window.clearTimeout(abortTimer)
      if (stopped) return
      failures = ok ? 0 : failures + 1
      lastSettledAt = Date.now()
      schedule(failures >= 2 ? backoffMs : nextInterval())
    }
    // The abort is also the settle: a transport that never rejects an
    // aborted request must not wedge the poller (or the page-wide cap).
    const abortTimer = window.setTimeout(() => {
      ctrl.abort()
      settle(false)
    }, timeoutMs)
    let p: Promise<unknown>
    try {
      p = Promise.resolve(fn(ctrl.signal))
    } catch (e) {
      p = Promise.reject(e)
    }
    p.then(() => settle(true), () => settle(false))
  }

  // Back to the normal cadence the moment the page shows: a poll already due
  // runs now, otherwise the long hidden wait shrinks to the normal remainder.
  const onVisibility = () => {
    if (stopped || pageHidden() || inFlight || failures >= 2) return
    const due = lastSettledAt + opts.intervalMs - Date.now()
    if (due <= 0) {
      clearTimer()
      run()
    } else {
      schedule(due)
    }
  }
  const watchVisibility = hiddenOpt !== undefined && typeof document !== 'undefined'
  if (watchVisibility) document.addEventListener('visibilitychange', onVisibility)

  if (opts.immediate === false) schedule(nextInterval())
  else run()

  return {
    stop: () => {
      if (stopped) return
      stopped = true
      if (watchVisibility) document.removeEventListener('visibilitychange', onVisibility)
      clearTimer()
      if (inFlight) {
        const c = inFlight
        inFlight = null
        c.abort()
        inFlightCount = Math.max(0, inFlightCount - 1)
      }
    },
    kick: () => {
      if (stopped || inFlight) return
      clearTimer()
      run()
    },
  }
}

/**
 * React form: `usePoll(fn, [deps], { intervalMs })`. `fn` is read through a
 * ref, so a changing closure never restarts the schedule; pass `enabled:
 * false` to pause (the schedule restarts when it flips back).
 */
export function usePoll(
  fn: PollFn,
  deps: ReadonlyArray<unknown>,
  opts: PollOptions & { enabled?: boolean },
): void {
  const fnRef = useRef(fn)
  useEffect(() => {
    fnRef.current = fn
  })
  const { intervalMs, immediate, timeoutMs, backoffMs, hiddenIntervalMs } = opts
  const enabled = opts.enabled !== false
  // Read through a ref: an inline arrow is a new value every render and must
  // not restart the poller (which would also fire an immediate poll).
  const hiddenRef = useRef(hiddenIntervalMs)
  useEffect(() => {
    hiddenRef.current = hiddenIntervalMs
  })
  const hasHidden = hiddenIntervalMs !== undefined
  useEffect(() => {
    if (!enabled) return
    const h = startPoll(s => fnRef.current(s), {
      intervalMs, immediate, timeoutMs, backoffMs,
      hiddenIntervalMs: hasHidden
        ? () => {
            const v = hiddenRef.current
            return typeof v === 'function' ? v() : (v ?? intervalMs)
          }
        : undefined,
    })
    return h.stop
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, intervalMs, immediate, timeoutMs, backoffMs, hasHidden, ...deps])
}
