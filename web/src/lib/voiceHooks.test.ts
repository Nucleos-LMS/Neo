import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import {
  cacheVoiceMediaHooks, voiceStateChanged, voiceUserSpeech, _setSenderForTest,
  END_DEBOUNCE_MS, USER_HOLD_MS, type VoiceEvent,
} from './voiceHooks'

describe('voiceHooks', () => {
  let sent: VoiceEvent[]
  beforeEach(() => {
    vi.useFakeTimers()
    localStorage.clear()
    sent = []
    _setSenderForTest(e => { sent.push(e) })
  })
  afterEach(() => {
    _setSenderForTest(null)
    vi.useRealTimers()
  })

  it('sends nothing while the setting is OFF (the default)', () => {
    voiceStateChanged('listening', 'starting')
    voiceStateChanged('speaking', 'listening')
    voiceUserSpeech()
    vi.advanceTimersByTime(USER_HOLD_MS + 1000)
    expect(sent).toEqual([])
  })

  it('start at "starting", one start for starting->speaking, debounced end', () => {
    cacheVoiceMediaHooks(true)
    voiceStateChanged('listening', 'starting')
    voiceStateChanged('starting', 'speaking')
    expect(sent).toEqual(['speak_start'])
    voiceStateChanged('speaking', 'listening')
    expect(sent).toEqual(['speak_start'])
    vi.advanceTimersByTime(END_DEBOUNCE_MS)
    expect(sent).toEqual(['speak_start', 'speak_end'])
  })

  it('a queued next reply inside the debounce cancels the end (no flapping)', () => {
    cacheVoiceMediaHooks(true)
    voiceStateChanged('listening', 'speaking')
    voiceStateChanged('speaking', 'listening')
    vi.advanceTimersByTime(END_DEBOUNCE_MS - 100)
    voiceStateChanged('listening', 'starting')
    vi.advanceTimersByTime(END_DEBOUNCE_MS * 3)
    expect(sent).toEqual(['speak_start'])
  })

  it('turning hands-free off restores at once', () => {
    cacheVoiceMediaHooks(true)
    voiceStateChanged('listening', 'speaking')
    voiceStateChanged('speaking', 'off')
    expect(sent).toEqual(['speak_start', 'speak_end'])
  })

  it('never sends an end without a start', () => {
    cacheVoiceMediaHooks(true)
    voiceStateChanged('speaking', 'off')
    voiceStateChanged('speaking', 'listening')
    vi.advanceTimersByTime(END_DEBOUNCE_MS * 2)
    expect(sent).toEqual([])
  })

  it('a barge-in keeps the music down until Neo answers', () => {
    cacheVoiceMediaHooks(true)
    voiceStateChanged('listening', 'speaking')
    voiceStateChanged('speaking', 'listening')   // the barge stops playback
    voiceUserSpeech()                             // ...then reports speech
    vi.advanceTimersByTime(END_DEBOUNCE_MS * 2)
    expect(sent).toEqual(['speak_start'])
    voiceStateChanged('sending', 'starting')      // the reply
    voiceStateChanged('speaking', 'listening')
    vi.advanceTimersByTime(END_DEBOUNCE_MS)
    expect(sent).toEqual(['speak_start', 'speak_end'])
  })

  it('the person talking first ducks; a dropped utterance restores after the hold', () => {
    cacheVoiceMediaHooks(true)
    voiceUserSpeech()
    expect(sent).toEqual(['user_speech_start'])
    vi.advanceTimersByTime(USER_HOLD_MS)
    expect(sent).toEqual(['user_speech_start', 'speak_end'])
  })

  it('emit is synchronous and never awaits the network', () => {
    cacheVoiceMediaHooks(true)
    _setSenderForTest(null)
    let resolve: (r: Response) => void = () => {}
    const fetchMock = vi.fn(() => new Promise<Response>(r => { resolve = r }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      const t0 = performance.now()
      voiceStateChanged('listening', 'starting')
      expect(performance.now() - t0).toBeLessThan(50)
      expect(fetchMock).toHaveBeenCalledTimes(1)
      const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
      expect(url).toBe('/api/voice/events')
      expect(init.keepalive).toBe(true)
      expect(JSON.parse(String(init.body))).toEqual({ event: 'speak_start' })
      resolve(new Response('{}'))
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('a failing network never throws into the player', () => {
    cacheVoiceMediaHooks(true)
    _setSenderForTest(null)
    vi.stubGlobal('fetch', vi.fn(() => { throw new Error('offline') }))
    try {
      expect(() => voiceStateChanged('listening', 'starting')).not.toThrow()
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
