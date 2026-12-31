import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { cacheSentChime, playSentChime, primeSentChime, sentChimeSetting, _resetSentChimeForTests } from './sentChime'

function ctx(state = 'running') {
  const started: unknown[] = []
  return {
    started,
    c: {
      state,
      destination: {},
      resume: vi.fn(async function (this: { state: string }) { this.state = 'running' }),
      suspend: vi.fn(async function (this: { state: string }) { this.state = 'suspended' }),
      decodeAudioData: vi.fn(async () => ({ duration: 0.3 })),
      createBufferSource: () => ({ buffer: null, onended: null, connect() {}, start() { started.push(1) } }),
    } as unknown as AudioContext,
  }
}

beforeEach(() => {
  localStorage.clear()
  _resetSentChimeForTests()
  vi.stubGlobal('fetch', vi.fn(async () => new Response(new ArrayBuffer(16))))
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(() => Promise.resolve())
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
})
afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('sent chime setting', () => {
  it('is ON by default, and only an explicit false turns it off', () => {
    expect(sentChimeSetting()).toBe(true)
    cacheSentChime(undefined)
    expect(sentChimeSetting()).toBe(true)
    cacheSentChime(false)
    expect(sentChimeSetting()).toBe(false)
    cacheSentChime(true)
    expect(sentChimeSetting()).toBe(true)
  })
})

describe('playSentChime', () => {
  it("plays through the caller's running context, never a media element", async () => {
    const { c, started } = ctx()
    expect(await playSentChime({ ctx: c })).toBe('webaudio')
    expect(started).toHaveLength(1)
    expect(HTMLMediaElement.prototype.play).not.toHaveBeenCalled()
  })

  it('off means silent', async () => {
    cacheSentChime(false)
    const { c, started } = ctx()
    expect(await playSentChime({ ctx: c })).toBe('off')
    expect(started).toHaveLength(0)
  })

  it("a suspended caller context isn't forced; the dedicated element plays instead", async () => {
    const { c, started } = ctx('suspended')
    expect(await playSentChime({ ctx: c })).toBe('element')
    expect(started).toHaveLength(0)
    expect(c.resume).not.toHaveBeenCalled()
  })

  it('its own primed context is woken for the chime (mic-mode dictation)', async () => {
    const own = ctx('suspended')
    vi.stubGlobal('AudioContext', vi.fn(function () { return own.c }))
    primeSentChime({ element: false })
    await new Promise(r => setTimeout(r, 0))
    expect(await playSentChime()).toBe('webaudio')
    expect(own.started).toHaveLength(1)
  })

  it('reports a failure instead of throwing', async () => {
    vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(() => Promise.reject(Object.assign(new Error('x'), { name: 'NotAllowedError' })))
    const seen: string[] = []
    expect(await playSentChime({ onReport: (r, d) => seen.push(`${r}:${d}`) })).toBe('failed')
    expect(seen).toEqual(['failed:NotAllowedError'])
  })
})
