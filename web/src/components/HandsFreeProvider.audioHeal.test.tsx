import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { useEffect, useRef } from 'react'
import { useHandsFree, type HandsFree } from '../lib/handsFree'
import type { Speakable } from '../lib/speakable'

vi.mock('../lib/api', async orig => ({
  ...(await orig<typeof import('../lib/api')>()),
  ttsSpeech: vi.fn(async (text: string) => ({ url: `https://tts.test/${encodeURIComponent(text.slice(0, 24))}.mp3` })),
  // The segment a reading starts on goes through the streaming route (P3).
  ttsSpeechFirst: vi.fn(async (text: string) => ({ url: `https://tts.test/${encodeURIComponent(text.slice(0, 24))}.mp3` })),
}))

import { HandsFreeProvider } from './HandsFreeProvider'
import { voiceRec } from '../lib/voiceRecorder'
import { ttsSpeech, ttsSpeechFirst } from '../lib/api'

/**
 * Self-healing playback + the one-speak-owner rule (Avery: "the
 * audio keeps dying; I have to turn hands-free off and on"; "after I reply to
 * paragraph two, resume where you were"). The REAL provider, jsdom media
 * mocked at the prototype: play() is what each test makes it.
 */

const hfRef: { current: HandsFree | null } = { current: null }
// Starts on the SECOND render, like VoiceThreadBridge: a child's effect on
// the very first commit runs before the provider has published its handlers.
function Grab() {
  const hf = useHandsFree()
  const started = useRef(false)
  const renders = useRef(0)
  useEffect(() => {
    hfRef.current = hf
    if (++renders.current < 2) return
    if (hf && !hf.active && !started.current) {
      started.current = true
      hf.startListening()
    }
  })
  return null
}
function Page({ items }: { items: Speakable[] }) {
  return (
    <HandsFreeProvider items={items} onSend={() => {}} taskNumber={3740}>
      <Grab />
    </HandsFreeProvider>
  )
}

type Ev = { name: string; data: Record<string, unknown> }
let events: Ev[] = []
const named = (n: string) => events.filter(e => e.name === n)
/** The element each play() was called on, and with which src. */
let plays: { el: HTMLMediaElement; src: string }[] = []
let playImpl: (src: string) => Promise<void> = () => Promise.resolve()
const isTts = (src: string) => src.startsWith('https://tts.test/')

beforeEach(() => {
  events = []
  plays = []
  hfRef.current = null
  playImpl = () => Promise.resolve()
  vi.spyOn(voiceRec, 'event').mockImplementation((name: string, data?: Record<string, unknown>) => {
    events.push({ name, data: data ?? {} })
  })
  vi.spyOn(voiceRec, 'snapshot').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(function (this: HTMLMediaElement) {
    const src = this.getAttribute('src') ?? ''
    plays.push({ el: this, src })
    return playImpl(src)
  })
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {})
})
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})

/** History already on screen when the session starts (never read). */
const OLD: Speakable = { id: '400', text: 'Old history.' }

const flush = (ms = 20) => act(async () => { await new Promise(r => setTimeout(r, ms)) })

/** Mount, start (speak-only: jsdom has no mic), then let `items` arrive. */
async function mountWith(items: Speakable[]) {
  const r = render(<Page items={[OLD]} />)
  r.rerender(<Page items={[OLD]} />)
  await flush()
  await act(async () => { r.rerender(<Page items={[OLD, ...items]} />) })
  await flush()
  return r
}

const filler = ' It goes on for a while, with enough words that the reader keeps it as a paragraph of its own rather than folding it into the next one.'
const A: Speakable = { id: '501', text: `First paragraph of the long reply.${filler.repeat(2)}\n\nSecond paragraph of the long reply.${filler.repeat(2)}` }
const B: Speakable = { id: '502', text: 'A newer message.' }

describe('first sentence first (voice P3)', () => {
  it('the first sentence is its own clip, fetched through the streaming route; the rest via /tts', async () => {
    vi.mocked(ttsSpeech).mockClear()
    vi.mocked(ttsSpeechFirst).mockClear()
    const r = await mountWith([A])
    expect(vi.mocked(ttsSpeechFirst).mock.calls.map(c => c[0])).toEqual(['First paragraph of the long reply.'])
    // The rest of paragraph one is prefetched while the sentence plays.
    expect(vi.mocked(ttsSpeech).mock.calls.map(c => c[0])).toEqual([filler.repeat(2).trim()])
    expect(named('tts_play').map(e => e.data.text)).toEqual(['First paragraph of the long reply.'])
    expect(named('speak')[0].data.paras).toBe(3)
    r.unmount()
  })
})

describe('stale element events never drive the reader', () => {
  it("a second 'ended' for a paragraph that already ended is ignored (no double advance)", async () => {
    const one = { id: '601', text: 'One short paragraph.' }
    const r = await mountWith([one])
    const p = plays.filter(x => isTts(x.src))
    expect(p).toHaveLength(1)
    const el = p[0].el
    const onended = el.onended
    await act(async () => { el.dispatchEvent(new Event('ended')) })
    // The very same handler firing again (the chime / a reload re-firing a
    // handler left on the shared element) must not end the paragraph twice.
    await act(async () => { onended?.call(el, new Event('ended')) })
    await flush()
    expect(named('tts_ended')).toHaveLength(1)
    expect(named('audio_stale_event').length).toBeGreaterThan(0)
    r.unmount()
  })
})

describe('a wedged play() heals itself: retry once, then "Tap to hear"', () => {
  it('play pending > 3s rebuilds the element and retries the SAME paragraph; a second wedge parks it', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false })
    playImpl = src => (isTts(src) ? new Promise(() => {}) : Promise.resolve())
    const r = render(<Page items={[OLD]} />)
    r.rerender(<Page items={[OLD]} />)
    await act(async () => { await vi.advanceTimersByTimeAsync(20) })
    await act(async () => { r.rerender(<Page items={[OLD, A]} />) })
    await act(async () => { await vi.advanceTimersByTimeAsync(50) })
    expect(named('tts_play').map(e => e.data.para)).toEqual([0])
    const loads = (HTMLMediaElement.prototype.load as unknown as { mock: { calls: unknown[] } }).mock.calls.length

    await act(async () => { await vi.advanceTimersByTimeAsync(3_300) })
    const heal1 = named('audio_heal')
    expect(heal1.map(e => [e.data.why, e.data.action])).toEqual([['play_pending', 'retry']])
    expect((HTMLMediaElement.prototype.load as unknown as { mock: { calls: unknown[] } }).mock.calls.length).toBeGreaterThan(loads)
    expect(named('tts_play').map(e => [e.data.item, e.data.para])).toEqual([['501', 0], ['501', 0]])
    expect(named('cursor_resume').at(-1)?.data.why).toBe('heal:play_pending')

    await act(async () => { await vi.advanceTimersByTimeAsync(3_300) })
    expect(named('audio_heal').map(e => e.data.action)).toEqual(['retry', 'park_tap'])
    expect(hfRef.current?.error).toBe('Tap to hear the reply.')
    expect(['listening', 'waiting']).toContain(hfRef.current?.state)
    // Parked, silent: no third attempt on its own.
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
    expect(named('tts_play')).toHaveLength(2)

    // Any tap: a FRESH element inside the gesture, and the same paragraph again.
    playImpl = () => Promise.resolve()
    const before = plays.at(-1)!.el
    await act(async () => { document.body.click() })
    await act(async () => { await vi.advanceTimersByTimeAsync(50) })
    expect(named('audio_heal').at(-1)?.data.action).toBe('new_element')
    expect(named('tts_play').map(e => [e.data.item, e.data.para]).at(-1)).toEqual(['501', 0])
    expect(plays.filter(x => isTts(x.src)).at(-1)!.el).not.toBe(before)
    r.unmount()
  })

  it('a started paragraph whose clock stops is healed (tts_silent + retry), not left speaking over silence', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false })
    const r = render(<Page items={[OLD]} />)
    r.rerender(<Page items={[OLD]} />)
    await act(async () => { await vi.advanceTimersByTimeAsync(20) })
    await act(async () => { r.rerender(<Page items={[OLD, A]} />) })
    await act(async () => { await vi.advanceTimersByTimeAsync(2_500) }) // currentTime never moves in jsdom
    expect(named('tts_silent')).toHaveLength(1)
    expect(named('audio_heal')[0].data).toMatchObject({ why: 'clock_stuck', action: 'retry' })
    expect(named('audio_hb').length).toBeGreaterThan(0)
    expect(named('audio_hb')[0].data).toHaveProperty('readyState')
    r.unmount()
  })
})

describe('one speak owner: the newest speak wins', () => {
  it('resuming the parked reply is not overtaken by a newer message in the same tick', async () => {
    // Paragraph 2 of A needs a tap → cursor parked on it, audio blocked.
    playImpl = src => (isTts(src) && src.includes('Second')
      ? Promise.reject(new DOMException('needs a tap', 'NotAllowedError'))
      : Promise.resolve())
    const r = await mountWith([A])
    const el = plays.filter(x => isTts(x.src))[0].el
    // A's first paragraph is TWO segments: its first sentence, then the rest
    // (lib/speechSegments, voice P3). Both end → "Second…" is rejected.
    await act(async () => { el.dispatchEvent(new Event('ended')) }) // first sentence done
    await flush()
    expect(hfRef.current?.error).toBeNull()
    await act(async () => { el.dispatchEvent(new Event('ended')) }) // rest of para 0 done → "Second" rejected
    await flush()
    expect(hfRef.current?.error).toBe('Tap to hear the reply.')
    // B lands while blocked.
    await act(async () => { r.rerender(<Page items={[OLD, A, B]} />) })
    await flush()
    playImpl = () => Promise.resolve()
    const n = named('speak').length
    await act(async () => {
      hfRef.current!.resumeReading!()
      // Same tick, before React re-renders: anything that asks "read next?"
      hfRef.current!.editBuffer('')
    })
    await flush()
    const after = named('speak').slice(n).map(e => e.data.item)
    expect(after[0]).toBe('501')
    expect(after).not.toContain('502')
    r.unmount()
  })
})
