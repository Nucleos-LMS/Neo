import { describe, it, expect, beforeEach, vi, afterEach } from 'vitest'
import { requestCarry, carryPending, takeArrival, stashMic, takeCarriedMic, resetCarry, CARRY_MS } from './voiceCarry'
import { parkAudioGesture, takeAudioGesture } from './audioUnlock'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

function fakeStream(state: 'live' | 'ended' = 'live') {
  const track = { readyState: state, stop: vi.fn() }
  return { stream: { getTracks: () => [track], getAudioTracks: () => [track] } as unknown as MediaStream, track }
}
const fakeCtx = (state = 'running') => ({ state, close: vi.fn(() => Promise.resolve()) }) as unknown as AudioContext

describe('voiceCarry', () => {
  beforeEach(() => { vi.useFakeTimers(); resetCarry() })
  afterEach(() => { resetCarry(); vi.useRealTimers() })

  it('arrival is single-use and only for the target thread', () => {
    expect(carryPending(undefined)).toBe(false)
    requestCarry(1, 2)
    expect(carryPending(undefined)).toBe(true)
    expect(takeArrival(3)).toBeNull()
    expect(takeArrival(2)).toEqual({ from: 1 })
    expect(takeArrival(2)).toBeNull()
  })
  it('expires: a stale carry never resumes listening', () => {
    requestCarry(1, 2)
    vi.advanceTimersByTime(CARRY_MS)
    expect(carryPending(undefined)).toBe(false)
    expect(takeArrival(2)).toBeNull()
  })
  it('hands the live mic + context across', () => {
    const { stream, track } = fakeStream()
    const ctx = fakeCtx()
    stashMic(stream, ctx)
    const got = takeCarriedMic()
    expect(got?.stream).toBe(stream)
    expect(got?.ctx).toBe(ctx)
    expect(track.stop).not.toHaveBeenCalled()
    expect(takeCarriedMic()).toBeNull()
  })
  it('never leaves a hot mic behind: unclaimed mic is released', () => {
    const { stream, track } = fakeStream()
    const ctx = fakeCtx()
    stashMic(stream, ctx)
    vi.advanceTimersByTime(CARRY_MS)
    expect(track.stop).toHaveBeenCalled()
    expect((ctx as unknown as { close: ReturnType<typeof vi.fn> }).close).toHaveBeenCalled()
    expect(takeCarriedMic()).toBeNull()
  })
  it('a dead stream is not adopted', () => {
    const { stream, track } = fakeStream('ended')
    stashMic(stream, null)
    expect(takeCarriedMic()).toBeNull()
    expect(track.stop).toHaveBeenCalled()
  })
  it('a closed context is dropped, the stream kept', () => {
    const { stream } = fakeStream()
    stashMic(stream, fakeCtx('closed'))
    expect(takeCarriedMic()).toEqual({ stream, ctx: null })
  })
  it('parkAudioGesture hands the unlocked element to the next session', () => {
    const el = {} as HTMLAudioElement
    parkAudioGesture(el)
    expect(takeAudioGesture()).toBe(el)
    expect(takeAudioGesture()).toBeNull()
  })
})

describe('HandsFreeProvider adopts the carried mic (merge guard)', () => {
  // The mic self-repair rewrite of acquireMic conflicted with this; a
  // resolution that kept only one side silently dropped the hand-off and
  // left Neo deaf after "go to task N" on iOS.
  const src = readFileSync(resolve(__dirname, '../components/HandsFreeProvider.tsx'), 'utf8')
  const start = src.indexOf('const acquireMic = useCallback(')
  const body = src.slice(start, src.indexOf('}, [startLoop', start))
  it('acquireMic takes the carried stream before asking for a new one', () => {
    expect(start).toBeGreaterThan(0)
    const take = body.indexOf('takeCarriedMic()')
    expect(take).toBeGreaterThan(0)
    expect(take).toBeLessThan(body.indexOf('getUserMedia('))
    expect(body).toMatch(/carried\s*\?\s*Promise\.resolve\(carried\.stream\)/)
    expect(body).toMatch(/carried\?\.ctx\s*\?\?\s*new AC\(\)/)
  })
  it('keeps the self-repair stale guard on the adopted stream too', () => {
    expect(body).toContain('++micSeqRef.current')
    expect(body).toMatch(/if \(stale\(\)\)/)
  })
})
