import { describe, it, expect } from 'vitest'
import { prerollPlan, prerollPick, PreRoll, PREROLL_MS, type RecLike } from './preroll'

describe('prerollPlan', () => {
  it('starts the first segment immediately', () => {
    expect(prerollPlan([], 0)).toEqual({ start: true, drop: [] })
  })
  it('rotates every window and keeps at most two', () => {
    expect(prerollPlan([0], 100)).toEqual({ start: false, drop: [] })
    expect(prerollPlan([0], PREROLL_MS)).toEqual({ start: true, drop: [] })
    expect(prerollPlan([0, 500], 900)).toEqual({ start: false, drop: [] })
    expect(prerollPlan([0, 500], 1000)).toEqual({ start: true, drop: [0] })
  })
})

describe('prerollPick', () => {
  it('adopts the newest segment with a full window of audio', () => {
    expect(prerollPick([0, 500], 700)).toBe(0) // 700ms of pre-roll
    expect(prerollPick([0, 500], 1000)).toBe(1) // 500ms, newest qualifying
  })
  it('falls back to the oldest when none is full yet', () => {
    expect(prerollPick([0], 200)).toBe(0)
    expect(prerollPick([], 200)).toBe(-1)
  })
})

function fakeRec(): RecLike & { stopped: boolean } {
  const r = {
    state: 'inactive', stopped: false,
    ondataavailable: null, onstop: null,
    start() { r.state = 'recording' },
    stop() { r.state = 'inactive'; r.stopped = true },
  } as RecLike & { stopped: boolean }
  return r
}

describe('PreRoll', () => {
  it('a barge keeps the audio from before the trip, still recording', () => {
    const made: ReturnType<typeof fakeRec>[] = []
    const make = () => { const r = fakeRec(); made.push(r); return r }
    const p = new PreRoll()
    for (let t = 0; t <= 1200; t += 20) p.tick(t, make)
    expect(p.size).toBe(2)
    // started at 0, 500, 1000; the one from 0 was dropped
    expect(made[0].stopped).toBe(true)
    const seg = p.take(1200)!
    expect(seg.startedAt).toBe(500) // 700ms of pre-roll
    expect(seg.rec.state).toBe('recording')
    expect(made[2].stopped).toBe(true) // the other is dropped
    expect(p.size).toBe(0)
  })
  it('chunks land in the segment so they become the utterance', () => {
    const p = new PreRoll()
    const r = fakeRec()
    p.tick(0, () => r)
    r.ondataavailable!({ data: new Blob(['x']) })
    expect(p.take(600)!.chunks).toHaveLength(1)
  })
  it('clear() drops everything (no barge = Neo\'s own voice)', () => {
    const p = new PreRoll()
    const r = fakeRec()
    p.tick(0, () => r)
    p.clear()
    expect(r.stopped).toBe(true)
    expect(p.take(1000)).toBeNull()
  })
  it('a platform that refuses a second recorder disables pre-roll until reset', () => {
    const p = new PreRoll()
    let calls = 0
    const bad = () => { calls++; throw new Error('one per stream') }
    p.tick(0, bad)
    p.tick(600, bad)
    expect(calls).toBe(1)
    p.reset()
    p.tick(700, bad)
    expect(calls).toBe(2)
  })
  it('no stream (null recorder) also stands down', () => {
    const p = new PreRoll()
    let calls = 0
    p.tick(0, () => { calls++; return null })
    p.tick(600, () => { calls++; return null })
    expect(p.size).toBe(0)
    expect(calls).toBe(1)
  })
})
