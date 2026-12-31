import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'

import { renderHook } from '@testing-library/react'

import { startPoll, usePoll } from './poll'
import {
  DRAFT_STATUS_POLL_MS,
  DRAFT_STATUS_HIDDEN_POLL_MS,
  draftStatusHiddenPollMs,
} from './draftStatusPoll'

// Every /status poll is a Microsoft Graph round, and a card in a
// background tab polled at the same 5 s as one on screen.

let hidden = false
function setHidden(v: boolean) {
  hidden = v
  document.dispatchEvent(new Event('visibilitychange'))
}

beforeEach(() => {
  vi.useFakeTimers()
  hidden = false
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
})
afterEach(() => {
  vi.useRealTimers()
  hidden = false
})

describe('draft status cadence', () => {
  it('is 5 s on screen and 15 s hidden, unless a send is scheduled', () => {
    expect(DRAFT_STATUS_POLL_MS).toBe(5_000)
    expect(DRAFT_STATUS_HIDDEN_POLL_MS).toBe(15_000)
    expect(draftStatusHiddenPollMs(null)).toBe(15_000)
    expect(draftStatusHiddenPollMs(undefined)).toBe(15_000)
    expect(draftStatusHiddenPollMs(1_900_000_000)).toBe(5_000)
  })
})

describe('startPoll hiddenIntervalMs', () => {
  it('polls at the hidden interval while the page is hidden', async () => {
    const fn = vi.fn(() => Promise.resolve())
    const h = startPoll(fn, { intervalMs: 5_000, hiddenIntervalMs: 15_000 })
    expect(fn).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(0) // first poll settles while visible
    hidden = true
    await vi.advanceTimersByTimeAsync(5_000) // the wait already scheduled
    expect(fn).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(14_999)
    expect(fn).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(1)
    expect(fn).toHaveBeenCalledTimes(3)
    h.stop()
  })

  it('never stops while hidden, and returns to 5 s when the page shows', async () => {
    const fn = vi.fn(() => Promise.resolve())
    hidden = true
    const h = startPoll(fn, { intervalMs: 5_000, hiddenIntervalMs: 15_000 })
    await vi.advanceTimersByTimeAsync(0)
    for (let i = 0; i < 3; i++) await vi.advanceTimersByTimeAsync(15_000)
    expect(fn).toHaveBeenCalledTimes(4)
    // 6 s into a 15 s hidden wait: the poll is already due at 5 s, runs now.
    await vi.advanceTimersByTimeAsync(6_000)
    expect(fn).toHaveBeenCalledTimes(4)
    setHidden(false)
    await vi.advanceTimersByTimeAsync(0)
    expect(fn).toHaveBeenCalledTimes(5)
    await vi.advanceTimersByTimeAsync(5_000)
    expect(fn).toHaveBeenCalledTimes(6)
    h.stop()
  })

  it('shrinks a long hidden wait to the normal remainder on show', async () => {
    const fn = vi.fn(() => Promise.resolve())
    hidden = true
    const h = startPoll(fn, { intervalMs: 5_000, hiddenIntervalMs: 15_000 })
    await vi.advanceTimersByTimeAsync(2_000)
    setHidden(false)
    await vi.advanceTimersByTimeAsync(2_999)
    expect(fn).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(fn).toHaveBeenCalledTimes(2)
    h.stop()
  })

  it('reads a function interval at every reschedule', async () => {
    const fn = vi.fn(() => Promise.resolve())
    let pending: number | null = 123
    hidden = true
    const h = startPoll(fn, {
      intervalMs: 5_000,
      hiddenIntervalMs: () => draftStatusHiddenPollMs(pending),
    })
    await vi.advanceTimersByTimeAsync(5_000)
    expect(fn).toHaveBeenCalledTimes(2) // scheduled send pending: still 5 s
    pending = null
    await vi.advanceTimersByTimeAsync(5_000)
    expect(fn).toHaveBeenCalledTimes(3)
    await vi.advanceTimersByTimeAsync(5_000)
    expect(fn).toHaveBeenCalledTimes(3) // now 15 s
    await vi.advanceTimersByTimeAsync(10_000)
    expect(fn).toHaveBeenCalledTimes(4)
    h.stop()
  })

  it('stop removes the visibility listener', async () => {
    const fn = vi.fn(() => Promise.resolve())
    const h = startPoll(fn, { intervalMs: 5_000, hiddenIntervalMs: 15_000 })
    await vi.advanceTimersByTimeAsync(0)
    const remove = vi.spyOn(document, 'removeEventListener')
    h.stop()
    expect(remove).toHaveBeenCalledWith('visibilitychange', expect.any(Function))
    remove.mockRestore()
    setHidden(true)
    setHidden(false)
    await vi.advanceTimersByTimeAsync(30_000)
    expect(fn).toHaveBeenCalledTimes(1)
  })

  it('without the option, a hidden page keeps the normal interval', async () => {
    const fn = vi.fn(() => Promise.resolve())
    hidden = true
    const h = startPoll(fn, { intervalMs: 5_000 })
    await vi.advanceTimersByTimeAsync(5_000)
    expect(fn).toHaveBeenCalledTimes(2)
    h.stop()
  })
})

describe('usePoll hiddenIntervalMs', () => {
  it('an inline function option does not restart the poller on re-render', async () => {
    const fn = vi.fn(() => Promise.resolve())
    const { rerender, unmount } = renderHook(({ n }: { n: number }) =>
      usePoll(fn, [], { intervalMs: 5_000, hiddenIntervalMs: () => 15_000 + n * 0 }),
      { initialProps: { n: 0 } })
    await vi.advanceTimersByTimeAsync(0)
    expect(fn).toHaveBeenCalledTimes(1)
    rerender({ n: 1 })
    rerender({ n: 2 })
    await vi.advanceTimersByTimeAsync(0)
    expect(fn).toHaveBeenCalledTimes(1)
    hidden = true
    await vi.advanceTimersByTimeAsync(5_000)
    expect(fn).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(10_000)
    expect(fn).toHaveBeenCalledTimes(2) // hidden: 15 s
    await vi.advanceTimersByTimeAsync(5_000)
    expect(fn).toHaveBeenCalledTimes(3)
    unmount()
  })
})
