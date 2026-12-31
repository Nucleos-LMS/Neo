import { describe, it, expect, vi } from 'vitest'
import { isSilent, watchSilentPlay, SILENT_PLAY_MS, type PlayClock } from './silentPlay'

function clock(over: Partial<PlayClock> = {}): PlayClock {
  return { currentTime: 0, ended: false, paused: false, ...over }
}

describe('silent-play watchdog (tts_started, but nothing comes out)', () => {
  it('a frozen clock is silent; a moving one or an ended clip is not', () => {
    expect(isSilent(clock({ currentTime: 0 }), 0)).toBe(true)
    expect(isSilent(clock({ currentTime: 0.02 }), 0)).toBe(true)
    expect(isSilent(clock({ currentTime: 1.2 }), 0)).toBe(false)
    expect(isSilent(clock({ currentTime: 0, ended: true }), 0)).toBe(false)
    // A resumed read measures from where it started, not from 0.
    expect(isSilent(clock({ currentTime: 12 }), 12)).toBe(true)
    expect(isSilent(clock({ currentTime: NaN }), 0)).toBe(true)
  })

  it('fires after ~1.5s when the clock never moves', () => {
    vi.useFakeTimers()
    const el = clock()
    const onSilent = vi.fn()
    watchSilentPlay(el, { alive: () => true, onSilent })
    vi.advanceTimersByTime(SILENT_PLAY_MS - 1)
    expect(onSilent).not.toHaveBeenCalled()
    vi.advanceTimersByTime(1)
    expect(onSilent).toHaveBeenCalledTimes(1)
    expect(onSilent.mock.calls[0][0]).toMatchObject({ startAt: 0, at: 0 })
    vi.useRealTimers()
  })

  it('stays quiet when audio is really playing', () => {
    vi.useFakeTimers()
    const el = clock()
    const onSilent = vi.fn()
    watchSilentPlay(el, { alive: () => true, onSilent })
    el.currentTime = 1.4
    vi.advanceTimersByTime(SILENT_PLAY_MS)
    expect(onSilent).not.toHaveBeenCalled()
    vi.useRealTimers()
  })

  it('does nothing once the paragraph is over (ended, barged, next paragraph) or cancelled', () => {
    vi.useFakeTimers()
    const onSilent = vi.fn()
    watchSilentPlay(clock(), { alive: () => false, onSilent })
    const cancel = watchSilentPlay(clock(), { alive: () => true, onSilent })
    cancel()
    vi.advanceTimersByTime(SILENT_PLAY_MS * 2)
    expect(onSilent).not.toHaveBeenCalled()
    vi.useRealTimers()
  })
})
