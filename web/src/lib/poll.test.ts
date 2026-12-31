import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'

import {
  startPoll,
  pollsInFlight,
  POLL_TIMEOUT_MS,
  POLL_BACKOFF_MS,
  POLL_MAX_IN_FLIGHT,
} from './poll'

// Background polling must never be able to hold every browser
// connection. These pin the three properties that stop that: no overlap, a
// page-wide cap, and a per-call abort.

type Deferred = { signal: AbortSignal; resolve: () => void; reject: () => void }

function deferredFn() {
  const calls: Deferred[] = []
  const fn = (signal: AbortSignal) =>
    new Promise<void>((resolve, reject) => { calls.push({ signal, resolve, reject }) })
  return { fn, calls }
}

beforeEach(() => { vi.useFakeTimers() })
afterEach(() => { vi.useRealTimers() })

describe('startPoll', () => {
  it('never overlaps: a tick while the previous call is pending is skipped', async () => {
    const { fn, calls } = deferredFn()
    const h = startPoll(fn, { intervalMs: 1_000 })
    expect(calls.length).toBe(1)
    await vi.advanceTimersByTimeAsync(1_000)
    await vi.advanceTimersByTimeAsync(1_000)
    await vi.advanceTimersByTimeAsync(1_000)
    expect(calls.length).toBe(1)
    calls[0].resolve()
    await vi.advanceTimersByTimeAsync(0)
    expect(calls.length).toBe(1) // next one is scheduled, not fired
    await vi.advanceTimersByTimeAsync(1_000)
    expect(calls.length).toBe(2)
    h.stop()
  })

  it('aborts a call at the timeout and keeps polling afterwards', async () => {
    const { fn, calls } = deferredFn()
    const h = startPoll(fn, { intervalMs: 1_000 })
    expect(calls[0].signal.aborted).toBe(false)
    await vi.advanceTimersByTimeAsync(POLL_TIMEOUT_MS)
    expect(calls[0].signal.aborted).toBe(true)
    // The abandoned promise never settles; the poller must not care.
    expect(pollsInFlight()).toBe(0)
    await vi.advanceTimersByTimeAsync(1_000)
    expect(calls.length).toBe(2)
    h.stop()
  })

  it('caps polls in flight across the page and defers the rest', async () => {
    const a = deferredFn()
    const b = deferredFn()
    const c = deferredFn()
    const ha = startPoll(a.fn, { intervalMs: 1_000 })
    const hb = startPoll(b.fn, { intervalMs: 1_000 })
    const hc = startPoll(c.fn, { intervalMs: 1_000 })
    expect(POLL_MAX_IN_FLIGHT).toBe(2)
    expect(a.calls.length).toBe(1)
    expect(b.calls.length).toBe(1)
    expect(c.calls.length).toBe(0) // deferred, not dropped
    expect(pollsInFlight()).toBe(2)
    await vi.advanceTimersByTimeAsync(3_000)
    expect(c.calls.length).toBe(0)
    a.calls[0].resolve()
    await vi.advanceTimersByTimeAsync(1_000)
    expect(c.calls.length).toBe(1)
    expect(pollsInFlight()).toBe(2)
    ha.stop(); hb.stop(); hc.stop()
    expect(pollsInFlight()).toBe(0)
  })

  it('backs off after two consecutive failures and recovers on success', async () => {
    const { fn, calls } = deferredFn()
    const h = startPoll(fn, { intervalMs: 1_000 })
    calls[0].reject()
    await vi.advanceTimersByTimeAsync(1_000)
    expect(calls.length).toBe(2)
    calls[1].reject()
    await vi.advanceTimersByTimeAsync(1_000)
    expect(calls.length).toBe(2) // backed off
    await vi.advanceTimersByTimeAsync(POLL_BACKOFF_MS - 1_000)
    expect(calls.length).toBe(3)
    calls[2].resolve()
    await vi.advanceTimersByTimeAsync(1_000)
    expect(calls.length).toBe(4) // normal cadence again
    h.stop()
  })

  it('stop aborts the call in flight and releases its slot', () => {
    const { fn, calls } = deferredFn()
    const h = startPoll(fn, { intervalMs: 1_000 })
    expect(pollsInFlight()).toBe(1)
    h.stop()
    expect(calls[0].signal.aborted).toBe(true)
    expect(pollsInFlight()).toBe(0)
    h.stop() // idempotent
    expect(pollsInFlight()).toBe(0)
  })
})
