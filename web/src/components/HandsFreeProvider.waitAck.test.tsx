import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createRoot } from 'react-dom/client'
import { useEffect } from 'react'
import { useHandsFree, type HandsFree } from '../lib/handsFree'

vi.mock('../lib/api', async orig => ({
  ...(await orig<typeof import('../lib/api')>()),
  ttsSpeech: vi.fn(() => new Promise(() => {})),
  ttsSpeechFirst: vi.fn(() => new Promise(() => {})),
}))

import { HandsFreeProvider } from './HandsFreeProvider'
import { voiceRec } from '../lib/voiceRecorder'
import { FIRST_SPOKEN_BAR_MS, TTS_START_BUDGET_MS, WAIT_ACK_MS, WAIT_ACK_PREFIX, waitAckStep } from '../lib/waitAck'

/**
 * Avery's bar: the first spoken reply comes 1-5s after
 * the user stops talking. On 11-26 the brain took 10-148s to its first block. Here the
 * brain is STALLED (no reply ever lands) and hands-free must still start
 * saying something early enough that, with TTS start-up, sound begins inside
 * the bar.
 */
const hfRef: { current: HandsFree | null } = { current: null }
function Grab() {
  const hf = useHandsFree()
  useEffect(() => { hfRef.current = hf })
  return null
}

class FakeCtx {
  state = 'running'
  currentTime = 0
  sampleRate = 48000
  resume() { return Promise.resolve() }
  close() { return Promise.resolve() }
  addEventListener() {}
  removeEventListener() {}
  createMediaStreamSource() { return { connect() {}, disconnect() {} } }
  createAnalyser() {
    return { fftSize: 256, frequencyBinCount: 128, connect() {}, disconnect() {},
      getFloatTimeDomainData(a: Float32Array) { a.fill(0) }, getByteTimeDomainData(a: Uint8Array) { a.fill(128) } }
  }
}
class FakeRec {
  state = 'inactive'
  ondataavailable: unknown = null
  onstop: unknown = null
  mimeType = 'audio/webm'
  stream: unknown
  constructor(stream: unknown) { this.stream = stream }
  start() { this.state = 'recording' }
  stop() { this.state = 'inactive' }
  addEventListener() {}
  removeEventListener() {}
  static isTypeSupported() { return true }
}

type Ev = { type: string; data: Record<string, unknown>; at: number }
let events: Ev[] = []

beforeEach(() => {
  hfRef.current = null
  events = []
  vi.spyOn(voiceRec, 'event').mockImplementation((type: string, data?: Record<string, unknown>) => {
    events.push({ type, data: data ?? {}, at: performance.now() })
  })
  vi.spyOn(voiceRec, 'snapshot').mockImplementation(() => {})
  vi.spyOn(voiceRec, 'syncMic').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(() => Promise.resolve())
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {})
  const track = { readyState: 'live', muted: false, enabled: true, label: 'Mic', addEventListener() {}, removeEventListener() {}, stop() {}, getSettings: () => ({}) }
  const stream = { getTracks: () => [track], getAudioTracks: () => [track] }
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    value: { getUserMedia: vi.fn(() => Promise.resolve(stream)), addEventListener() {}, removeEventListener() {} },
  })
  vi.stubGlobal('AudioContext', FakeCtx)
  vi.stubGlobal('MediaRecorder', FakeRec)
})
afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

const sleep = (ms: number) => new Promise(res => setTimeout(res, ms))

describe('the 1-5s bar, with the brain stalled', () => {
  it('the budget itself fits the bar', () => {
    expect(WAIT_ACK_MS + TTS_START_BUDGET_MS).toBeLessThanOrEqual(FIRST_SPOKEN_BAR_MS)
    expect(WAIT_ACK_MS).toBeGreaterThanOrEqual(1_000)
  })

  it('never talks over the person, and never after the reply started', () => {
    const base = { sinceSendMs: 3_000, said: 0, replied: false, userTalking: false, speaking: false }
    expect(waitAckStep(base)).toBe('first')
    expect(waitAckStep({ ...base, userTalking: true })).toBeNull()
    expect(waitAckStep({ ...base, speaking: true })).toBeNull()
    expect(waitAckStep({ ...base, replied: true })).toBeNull()
    expect(waitAckStep({ ...base, sinceSendMs: WAIT_ACK_MS - 1 })).toBeNull()
  })

  it('a send with no reply is followed by a spoken line within the bar', async () => {
    const g = globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }
    const prevAct = g.IS_REACT_ACT_ENVIRONMENT
    g.IS_REACT_ACT_ENVIRONMENT = false
    const host = document.createElement('div')
    document.body.appendChild(host)
    const root = createRoot(host)
    // The brain never answers: onSend resolves (the message was posted), and
    // no reply item ever arrives in `items`.
    const onSend = vi.fn(() => Promise.resolve())
    try {
      root.render(<HandsFreeProvider items={[]} onSend={onSend} taskNumber={3941}><Grab /></HandsFreeProvider>)
      for (let i = 0; i < 100 && !hfRef.current; i++) await sleep(10)
      hfRef.current!.startListening()
      for (let i = 0; i < 200 && hfRef.current?.state !== 'listening'; i++) await sleep(10)
      hfRef.current!.editBuffer("This is way too slow, why does it take so long")
      await sleep(20)
      hfRef.current!.sendNow()
      for (let i = 0; i < 100 && !events.some(e => e.type === 'send'); i++) await sleep(10)
      const sendAt = events.find(e => e.type === 'send')!.at
      const deadline = FIRST_SPOKEN_BAR_MS - TTS_START_BUDGET_MS
      const spoke = () => events.find(e => e.type === 'speak' && String(e.data.item ?? '').startsWith(WAIT_ACK_PREFIX))
      for (let i = 0; i < (deadline + 500) / 25 && !spoke(); i++) await sleep(25)
      expect(onSend).toHaveBeenCalledTimes(1)
      const s = spoke()
      expect(s, 'nothing was said after the send').toBeTruthy()
      // Speaking started (TTS requested) early enough to be heard inside the bar.
      expect(s!.at - sendAt).toBeLessThanOrEqual(deadline)
      expect(s!.at - sendAt).toBeGreaterThanOrEqual(WAIT_ACK_MS - 50)
    } finally {
      root.unmount()
      host.remove()
      g.IS_REACT_ACT_ENVIRONMENT = prevAct
    }
  }, 10_000)
})
