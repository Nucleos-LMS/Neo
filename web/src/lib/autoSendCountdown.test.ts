import { describe, it, expect, vi } from 'vitest'
import {
  countdownArmed,
  countdownProgress,
  ringDashOffset,
  nextCountdown,
  setAutoSendCountdown,
  getAutoSendCountdown,
  subscribeAutoSendCountdown,
} from './autoSendCountdown'

const base = { active: true, capturing: true, sawSpeech: false, buffer: 'hello there', typed: false }

describe('countdownArmed (mirrors the auto-send precondition)', () => {
  it('arms on buffered words + silence while capturing', () => {
    expect(countdownArmed(base)).toBe(true)
  })
  it('new speech cancels it', () => {
    expect(countdownArmed({ ...base, sawSpeech: true })).toBe(false)
  })
  it('a keystroke (typed text) cancels it: typed text never auto-sends', () => {
    expect(countdownArmed({ ...base, typed: true })).toBe(false)
  })
  it('nothing buffered, not capturing (Neo reading), or mode off: no ring', () => {
    expect(countdownArmed({ ...base, buffer: '   ' })).toBe(false)
    expect(countdownArmed({ ...base, capturing: false })).toBe(false)
    expect(countdownArmed({ ...base, active: false })).toBe(false)
  })
})

describe('countdownProgress', () => {
  const c = { startedAt: 1000, durationMs: 3000 }
  it('fills linearly over the duration and clamps', () => {
    expect(countdownProgress(c, 1000)).toBe(0)
    expect(countdownProgress(c, 2500)).toBeCloseTo(0.5)
    expect(countdownProgress(c, 4000)).toBe(1)
    expect(countdownProgress(c, 9000)).toBe(1)
    expect(countdownProgress(c, 0)).toBe(0)
  })
  it('null / bad duration is empty, never NaN', () => {
    expect(countdownProgress(null, 5)).toBe(0)
    expect(countdownProgress({ startedAt: 0, durationMs: 0 }, 5)).toBe(0)
    expect(countdownProgress({ startedAt: NaN, durationMs: 3000 }, 5)).toBe(0)
  })
})

describe('ringDashOffset', () => {
  it('full offset when empty, zero when full', () => {
    expect(ringDashOffset(0, 100)).toBe(100)
    expect(ringDashOffset(1, 100)).toBe(0)
    expect(ringDashOffset(0.25, 100)).toBe(75)
    expect(ringDashOffset(2, 100)).toBe(0)
    expect(ringDashOffset(NaN, 100)).toBe(100)
  })
})

describe('nextCountdown', () => {
  it('starts back-dated by the silence already elapsed (ring is honest)', () => {
    expect(nextCountdown(null, true, 5000, 1200, 3000)).toEqual({ startedAt: 3800, durationMs: 3000 })
  })
  it('keeps the same countdown while armed (no drift)', () => {
    const cur = { startedAt: 3800, durationMs: 3000 }
    expect(nextCountdown(cur, true, 6000, 2200, 3000)).toBe(cur)
  })
  it('disarming resets; re-arming starts a fresh count', () => {
    const cur = { startedAt: 3800, durationMs: 3000 }
    expect(nextCountdown(cur, false, 6000, 0, 3000)).toBeNull()
    expect(nextCountdown(null, true, 7000, 0, 3000)).toEqual({ startedAt: 7000, durationMs: 3000 })
  })
})

describe('store', () => {
  it('notifies only on change', () => {
    const f = vi.fn()
    const off = subscribeAutoSendCountdown(f)
    const c = { startedAt: 1, durationMs: 3000 }
    setAutoSendCountdown(c)
    setAutoSendCountdown(c)
    expect(f).toHaveBeenCalledTimes(1)
    expect(getAutoSendCountdown()).toBe(c)
    setAutoSendCountdown(null)
    setAutoSendCountdown(null)
    expect(f).toHaveBeenCalledTimes(2)
    off()
  })
})
