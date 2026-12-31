import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { pollIntervalMs, startPoller, POLL_MS, HANDS_FREE_POLL_MS } from './pollCadence'

describe('pollIntervalMs', () => {
  it('750 ms while hands-free is live, 3 s otherwise', () => {
    expect(pollIntervalMs(true)).toBe(750)
    expect(pollIntervalMs(false)).toBe(3000)
    expect(HANDS_FREE_POLL_MS).toBeLessThan(POLL_MS)
  })
})

describe('startPoller: the interval switches with hands-free', () => {
  beforeEach(() => { vi.useFakeTimers() })
  afterEach(() => { vi.useRealTimers() })

  it('polls every 3 s normally, every 750 ms once hands-free is on, and back', async () => {
    let handsFree = false
    const tick = vi.fn()
    const p = startPoller(tick, () => pollIntervalMs(handsFree))

    await vi.advanceTimersByTimeAsync(2999)
    expect(tick).toHaveBeenCalledTimes(0)
    await vi.advanceTimersByTimeAsync(1)
    expect(tick).toHaveBeenCalledTimes(1)

    // Hands-free on: kick replaces the pending 3 s wait with a 750 ms one.
    handsFree = true
    p.kick()
    await vi.advanceTimersByTimeAsync(750)
    expect(tick).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(750 * 4)
    expect(tick).toHaveBeenCalledTimes(6)

    // Hands-free off: back to 3 s.
    handsFree = false
    p.kick()
    await vi.advanceTimersByTimeAsync(2999)
    expect(tick).toHaveBeenCalledTimes(6)
    await vi.advanceTimersByTimeAsync(1)
    expect(tick).toHaveBeenCalledTimes(7)
    p.stop()
  })

  it('without a kick the new cadence still applies from the next schedule', async () => {
    let handsFree = false
    const tick = vi.fn()
    const p = startPoller(tick, () => pollIntervalMs(handsFree))
    await vi.advanceTimersByTimeAsync(3000)
    expect(tick).toHaveBeenCalledTimes(1)
    handsFree = true
    await vi.advanceTimersByTimeAsync(3000) // the wait already armed at 3 s
    expect(tick).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(750)
    expect(tick).toHaveBeenCalledTimes(3)
    p.stop()
  })

  it('one tick at a time: a slow tick is not overlapped, and a kick mid-tick is a no-op', async () => {
    let release: () => void = () => {}
    let running = 0
    let maxRunning = 0
    const tick = vi.fn(() => new Promise<void>(r => {
      running++
      maxRunning = Math.max(maxRunning, running)
      release = () => { running--; r() }
    }))
    const p = startPoller(tick, () => 750)
    await vi.advanceTimersByTimeAsync(750)
    expect(tick).toHaveBeenCalledTimes(1)
    p.kick()
    await vi.advanceTimersByTimeAsync(5000)
    expect(tick).toHaveBeenCalledTimes(1)
    release()
    await vi.advanceTimersByTimeAsync(750)
    expect(tick).toHaveBeenCalledTimes(2)
    expect(maxRunning).toBe(1)
    p.stop()
  })

  it('a throwing tick keeps the loop alive; stop() ends it', async () => {
    const tick = vi.fn(() => { throw new Error('net') })
    const p = startPoller(tick, () => 750)
    await vi.advanceTimersByTimeAsync(1500)
    expect(tick).toHaveBeenCalledTimes(2)
    p.stop()
    p.kick()
    await vi.advanceTimersByTimeAsync(10000)
    expect(tick).toHaveBeenCalledTimes(2)
  })
})

describe('startPoller: a hung tick never freezes the thread', () => {
  beforeEach(() => { vi.useFakeTimers() })
  afterEach(() => { vi.useRealTimers() })

  it('abandons a tick that never settles and keeps polling', async () => {
    let calls = 0
    // The first tick hangs forever (iOS froze its request); later ones answer.
    const tick = vi.fn(() => (++calls === 1 ? new Promise<void>(() => {}) : undefined))
    const p = startPoller(tick, () => 1000, 5000)
    await vi.advanceTimersByTimeAsync(1000)
    expect(tick).toHaveBeenCalledTimes(1)
    // the old poller sat here forever; a kick could not move it
    p.kick()
    await vi.advanceTimersByTimeAsync(4990)
    expect(tick).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(20)
    expect(tick).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(1000)
    expect(tick).toHaveBeenCalledTimes(3)
    p.stop()
  })

  it('wake() (back from the background) abandons the stuck tick and polls now', async () => {
    let calls = 0
    const tick = vi.fn(() => (++calls === 1 ? new Promise<void>(() => {}) : undefined))
    const p = startPoller(tick, () => 3000)
    await vi.advanceTimersByTimeAsync(3000)
    expect(tick).toHaveBeenCalledTimes(1)
    p.wake()
    await vi.advanceTimersByTimeAsync(0)
    expect(tick).toHaveBeenCalledTimes(2)
    p.stop()
  })

  it('an abandoned tick that settles late does not start a second loop', async () => {
    let release: () => void = () => {}
    let calls = 0
    const tick = vi.fn(() =>
      ++calls === 1 ? new Promise<void>(r => { release = r }) : undefined)
    const p = startPoller(tick, () => 1000, 5000)
    await vi.advanceTimersByTimeAsync(1000)
    p.wake()
    await vi.advanceTimersByTimeAsync(0)
    expect(tick).toHaveBeenCalledTimes(2)
    release()
    await vi.advanceTimersByTimeAsync(0)
    // one loop: exactly one tick per second from here
    await vi.advanceTimersByTimeAsync(3000)
    expect(tick).toHaveBeenCalledTimes(5)
    p.stop()
  })
})
