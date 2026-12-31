import { describe, it, expect, beforeEach, vi, afterEach } from 'vitest'
import {
  joinText,
  applyLive,
  liveAll,
  replaceLiveSuffix,
  removeLiveSuffix,
  EMPTY_LIVE,
  openLiveTranscript,
  liveTranscriptUrl,
  _resetLiveFailures,
  liveDegraded,
  LIVE_COOLDOWN_MS,
} from './liveTranscript'

describe('transcript merge', () => {
  it('joinText joins with exactly one space', () => {
    expect(joinText('', 'hi')).toBe('hi')
    expect(joinText('hi', '')).toBe('hi')
    expect(joinText('hi  ', '  there')).toBe('hi there')
    expect(joinText('', '')).toBe('')
  })

  it('a final commits and clears the interim; an interim replaces the interim', () => {
    let s = applyLive(EMPTY_LIVE, { type: 'interim', text: 'hel' })
    expect(s).toEqual({ finals: '', interim: 'hel' })
    s = applyLive(s, { type: 'interim', text: 'hello wor' })
    expect(s).toEqual({ finals: '', interim: 'hello wor' })
    s = applyLive(s, { type: 'final', text: 'Hello world.' })
    expect(s).toEqual({ finals: 'Hello world.', interim: '' })
    s = applyLive(s, { type: 'interim', text: 'and' })
    expect(liveAll(s)).toBe('Hello world. and')
    s = applyLive(s, { type: 'final', text: 'And more.' })
    expect(liveAll(s)).toBe('Hello world. And more.')
  })

  it('replaceLiveSuffix swaps the streamed tail for the full-clip transcript', () => {
    expect(replaceLiveSuffix('Typed. hello wor', 'hello wor', 'Hello world.')).toBe('Typed. Hello world.')
    // nothing streamed: plain append
    expect(replaceLiveSuffix('Typed.', '', 'Hello.')).toBe('Typed. Hello.')
    // empty replacement keeps the live text
    expect(replaceLiveSuffix('a b', 'b', '')).toBe('a b')
    // user edited the live words: never overwrite, append instead
    expect(replaceLiveSuffix('a B edited', 'b', 'Bee.')).toBe('a B edited Bee.')
    // word boundary: "xhello" does not end with the word "hello"
    expect(replaceLiveSuffix('xhello', 'hello', 'Hi.')).toBe('xhello Hi.')
  })

  it('removeLiveSuffix drops a cancelled take only when untouched', () => {
    expect(removeLiveSuffix('Typed. some words', 'some words')).toBe('Typed.')
    expect(removeLiveSuffix('some words', 'some words')).toBe('')
    expect(removeLiveSuffix('some words edited', 'some words')).toBe('some words edited')
    expect(removeLiveSuffix('abc', '')).toBe('abc')
  })
})

/* ------------------------------ the client ----------------------------- */

class FakeWS {
  static last: FakeWS
  readyState = 0
  binaryType = ''
  sent: unknown[] = []
  closed = false
  onopen: ((e: unknown) => void) | null = null
  onmessage: ((e: { data: unknown }) => void) | null = null
  onerror: ((e: unknown) => void) | null = null
  onclose: ((e: unknown) => void) | null = null
  url: string
  constructor(url: string) {
    this.url = url
    FakeWS.last = this
  }
  send(d: unknown) {
    this.sent.push(d)
  }
  close() {
    if (this.closed) return
    this.closed = true
    this.readyState = 3
    this.onclose?.({})
  }
  open() {
    this.readyState = 1
    this.onopen?.({})
  }
  msg(o: object) {
    this.onmessage?.({ data: JSON.stringify(o) })
  }
}

const blob = (s: string) => new Blob([s])
const open = (h = {}) =>
  openLiveTranscript(h, { url: 'ws://x/api/transcribe/live', WebSocketImpl: FakeWS as never })

describe('live client', () => {
  beforeEach(() => _resetLiveFailures())
  afterEach(() => vi.useRealTimers())

  it('builds a same-origin ws url', () => {
    expect(liveTranscriptUrl({ protocol: 'https:', host: 'echo.x' })).toBe('wss://echo.x/api/transcribe/live')
    expect(liveTranscriptUrl({ protocol: 'http:', host: 'localhost:5173' })).toBe('ws://localhost:5173/api/transcribe/live')
  })

  it('queues chunks while connecting and flushes them (then stop) on open', async () => {
    const s = open()!
    const ws = FakeWS.last
    s.push(blob('a'))
    s.push(blob('b'))
    expect(ws.sent).toEqual([])
    const p = s.finish()
    ws.open()
    expect(ws.sent.length).toBe(3)
    expect(ws.sent[2]).toBe(JSON.stringify({ type: 'stop' }))
    ws.msg({ type: 'final', text: 'Hi.' })
    ws.msg({ type: 'done' })
    expect(await p).toEqual({ ok: true, text: 'Hi.' })
  })

  it('streams interims and finals to the handlers; done → ok with finals', async () => {
    const onInterim = vi.fn()
    const onFinal = vi.fn()
    const s = open({ onInterim, onFinal })!
    const ws = FakeWS.last
    ws.open()
    s.push(blob('a'))
    ws.msg({ type: 'interim', text: 'hel' })
    ws.msg({ type: 'final', text: 'Hello.' })
    ws.msg({ type: 'interim', text: 'tra' })
    expect(onInterim).toHaveBeenCalledWith('hel')
    expect(onFinal).toHaveBeenCalledWith('Hello.')
    const p = s.finish()
    ws.msg({ type: 'done' })
    // The trailing interim is NOT part of an ok outcome.
    expect(await p).toEqual({ ok: true, text: 'Hello.' })
  })

  it('a server error → not ok, salvages finals + interim, onFail fires', async () => {
    const onFail = vi.fn()
    const s = open({ onFail })!
    const ws = FakeWS.last
    ws.open()
    ws.msg({ type: 'final', text: 'Part one.' })
    ws.msg({ type: 'interim', text: 'part two' })
    ws.msg({ type: 'error', error: 'stt_failed' })
    expect(onFail).toHaveBeenCalledOnce()
    expect(s.failed()).toBe(true)
    expect(await s.finish()).toEqual({ ok: false, text: 'Part one. part two' })
  })

  it('no done within the timeout → not ok (caller falls back)', async () => {
    vi.useFakeTimers()
    const s = open()!
    const ws = FakeWS.last
    ws.open()
    ws.msg({ type: 'final', text: 'Maybe.' })
    const p = s.finish(1000)
    vi.advanceTimersByTime(1001)
    expect(await p).toEqual({ ok: false, text: 'Maybe.' })
    expect(ws.closed).toBe(true)
  })

  it('socket closing before done → not ok', async () => {
    const s = open()!
    const ws = FakeWS.last
    ws.open()
    const p = s.finish()
    ws.close()
    expect((await p).ok).toBe(false)
  })

  it('abort is not a failure; three real failures disable live for the page', () => {
    for (let i = 0; i < 5; i++) {
      const s = open()!
      s.abort()
    }
    expect(open()).not.toBeNull()
    for (let i = 0; i < 3; i++) {
      open()
      FakeWS.last.msg({ type: 'error', error: 'stt_failed' })
    }
    expect(open()).toBeNull()
    _resetLiveFailures()
    expect(open()).not.toBeNull()
  })

  it('a disabled live path comes back after a cooldown, not only on reload', () => {
    vi.useFakeTimers()
    try {
      vi.setSystemTime(1_000_000)
      for (let i = 0; i < 3; i++) {
        open()
        FakeWS.last.msg({ type: 'error', error: 'stt_failed' })
      }
      expect(liveDegraded()).toBe(true)
      expect(open()).toBeNull()
      vi.setSystemTime(1_000_000 + LIVE_COOLDOWN_MS + 1)
      expect(liveDegraded()).toBe(false)
      // One probe take: it fails again, so the next cooldown is longer.
      open()
      FakeWS.last.msg({ type: 'error', error: 'stt_failed' })
      expect(open()).toBeNull()
      vi.setSystemTime(1_000_000 + 2 * LIVE_COOLDOWN_MS + 2)
      expect(open()).toBeNull()
      vi.setSystemTime(1_000_000 + 4 * LIVE_COOLDOWN_MS)
      // The probe succeeds: fully healthy again.
      open()
      FakeWS.last.msg({ type: 'done' })
      expect(liveDegraded()).toBe(false)
      open()
      FakeWS.last.msg({ type: 'error', error: 'stt_failed' })
      expect(open()).not.toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('a done resets the failure count', () => {
    for (let i = 0; i < 2; i++) {
      open()
      FakeWS.last.msg({ type: 'error', error: 'stt_failed' })
    }
    open()
    FakeWS.last.msg({ type: 'done' })
    open()
    FakeWS.last.msg({ type: 'error', error: 'stt_failed' })
    expect(open()).not.toBeNull()
  })
})
