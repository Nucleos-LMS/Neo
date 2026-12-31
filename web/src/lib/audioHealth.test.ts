import { describe, it, expect, vi } from 'vitest'
import {
  assessPlay, endedEarly, healAction, isStaleEvent, newPlayWatch, resetAudioElement, hbPayload,
  PLAY_PENDING_MS, CLOCK_STUCK_MS, FROZEN_GAP_MS, WATCH_TICK_MS,
} from './audioHealth'

const sample = (currentTime: number, o: Partial<{ paused: boolean; ended: boolean; duration: number }> = {}) =>
  ({ currentTime, paused: false, ended: false, duration: 10, ...o })

/** Tick the watch every WATCH_TICK_MS from t0 to t1, sampling `t(now)`. */
function run(w: ReturnType<typeof newPlayWatch>, t0: number, t1: number, t: (now: number) => number) {
  let last = null as ReturnType<typeof assessPlay> | null
  for (let now = t0; now <= t1; now += WATCH_TICK_MS) {
    last = assessPlay(w, sample(t(now)), now)
    if (last.fault) return { ...last, at: now }
  }
  return { ...last, at: t1 }
}

describe('assessPlay — the playback watch', () => {
  it('a play() still pending after PLAY_PENDING_MS is a fault', () => {
    const w = newPlayWatch({ key: 'k', token: 1, item: 'a', para: 0, now: 0 })
    const r = run(w, 0, 10_000, () => 0)
    expect(r.fault).toBe('play_pending')
    expect(r.at).toBeGreaterThanOrEqual(PLAY_PENDING_MS)
    expect(r.at).toBeLessThan(PLAY_PENDING_MS + 2 * WATCH_TICK_MS)
  })
  it('a started clock that stops moving is clock_stuck; a moving one is fine', () => {
    const w = newPlayWatch({ key: 'k', token: 1, item: 'a', para: 0, now: 0 })
    w.startedAt = 0
    expect(run(w, 0, 5_000, now => now / 1000).fault).toBeNull()
    const r = run(w, 5_000, 12_000, () => 5)
    expect(r.fault).toBe('clock_stuck')
    expect(r.at - 5_000).toBeGreaterThanOrEqual(CLOCK_STUCK_MS - WATCH_TICK_MS)
  })
  it('a frozen page (no ticks for FROZEN_GAP_MS) restarts the clocks instead of firing', () => {
    const w = newPlayWatch({ key: 'k', token: 1, item: 'a', para: 0, now: 0 })
    expect(assessPlay(w, sample(0), 100).fault).toBeNull()
    const thaw = assessPlay(w, sample(0), 100 + FROZEN_GAP_MS + 60_000)
    expect(thaw.fault).toBeNull()
    expect(thaw.frozenMs).toBeGreaterThanOrEqual(FROZEN_GAP_MS)
    // ...and it still fires if play() stays wedged after the thaw.
    const r = run(w, 100 + FROZEN_GAP_MS + 60_000 + WATCH_TICK_MS, 200_000, () => 0)
    expect(r.fault).toBe('play_pending')
  })
  it('ended is not a stuck clock', () => {
    const w = newPlayWatch({ key: 'k', token: 1, item: 'a', para: 0, now: 0 })
    w.startedAt = 0
    expect(assessPlay(w, sample(10, { ended: true }), 3_000).fault).toBeNull()
  })
})

describe('endedEarly / healAction / isStaleEvent', () => {
  it('an ended well short of a known duration is early', () => {
    expect(endedEarly({ currentTime: 2, duration: 10 })).toBe(true)
    expect(endedEarly({ currentTime: 9.8, duration: 10 })).toBe(false)
    expect(endedEarly({ currentTime: 0, duration: NaN })).toBe(false)
    expect(endedEarly({ currentTime: 0, duration: Infinity })).toBe(false)
  })
  it('one retry per paragraph, then park behind a tap', () => {
    expect(healAction(0)).toBe('retry')
    expect(healAction(1)).toBe('park_tap')
  })
  it('only the current play token drives the reader', () => {
    expect(isStaleEvent(3, 3)).toBe(false)
    expect(isStaleEvent(2, 3)).toBe(true)
    expect(isStaleEvent(3, null)).toBe(true)
  })
})

describe('resetAudioElement / hbPayload', () => {
  it('drops handlers, unloads the src and reloads (keeps the element)', () => {
    const el = document.createElement('audio')
    el.src = 'data:audio/wav;base64,AAAA'
    el.onended = () => {}
    el.onpause = () => {}
    const load = vi.spyOn(el, 'load').mockImplementation(() => {})
    vi.spyOn(el, 'pause').mockImplementation(() => {})
    resetAudioElement(el)
    expect(el.onended).toBeNull()
    expect(el.onpause).toBeNull()
    expect(el.hasAttribute('src')).toBe(false)
    expect(load).toHaveBeenCalled()
  })
  it('the heartbeat carries the fields the trace needs; outRms is honest null', () => {
    const w = newPlayWatch({ key: 'k', token: 1, item: 'a', para: 2, now: 1000 })
    const el = document.createElement('audio')
    const hb = hbPayload(w, el, 'suspended', 4500)
    expect(hb).toMatchObject({ tts_key: 'k', para: 2, ctxState: 'suspended', outRms: null, playPendingMs: 3500 })
    for (const f of ['paused', 'currentTime', 'duration', 'readyState', 'networkState', 'muted', 'volume']) expect(hb).toHaveProperty(f)
  })
})
