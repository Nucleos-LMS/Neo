import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createRoot } from 'react-dom/client'
import { useEffect } from 'react'
import { useHandsFree, type HandsFree } from '../lib/handsFree'

/**
 * EVERY HANDS-FREE SEND CHIMES — above all the silence AUTO-SEND.
 * The chime used to share the TTS <audio> element, and the read
 * that resumes right after a send took the element over ~2ms later and
 * aborted it (play_rejected sent_chime AbortError on nearly every auto-send). This drives a REAL auto-send through the real
 * provider — speech on the analyser, the clip transcribed, then
 * AUTO_SEND_SILENCE_MS of silence — and requires the chime to sound on its
 * own path. It fails if the auto-send stops chiming, if the chime goes back
 * onto the TTS element, or if the setting stops being honoured.
 */
const transcribe = vi.fn()
vi.mock('../lib/api', async orig => ({
  ...(await orig<typeof import('../lib/api')>()),
  ttsSpeech: vi.fn(() => new Promise(() => {})),
  ttsSpeechFirst: vi.fn(() => new Promise(() => {})),
  transcribeAudio: (...a: unknown[]) => transcribe(...a),
}))
// No live (websocket) transcript: the clip transcript is the words.
vi.mock('../lib/liveTranscript', async orig => ({
  ...(await orig<typeof import('../lib/liveTranscript')>()),
  openLiveTranscript: () => null,
}))

import { HandsFreeProvider } from './HandsFreeProvider'
import { voiceRec } from '../lib/voiceRecorder'
import { cacheSentChime, _resetSentChimeForTests, SENT_SRC } from '../lib/sentChime'

const hfRef: { current: HandsFree | null } = { current: null }
function Grab() {
  const hf = useHandsFree()
  useEffect(() => { hfRef.current = hf })
  return null
}

let loud = false
const chimes: number[] = []
class FakeCtx {
  state = 'running'
  currentTime = 0
  sampleRate = 48000
  destination = {}
  resume() { return Promise.resolve() }
  suspend() { return Promise.resolve() }
  close() { return Promise.resolve() }
  addEventListener() {}
  removeEventListener() {}
  decodeAudioData() { return Promise.resolve({ duration: 0.3 }) }
  createBufferSource() {
    return { buffer: null, onended: null, connect() {}, start() { chimes.push(performance.now()) } }
  }
  createMediaStreamSource() { return { connect() {}, disconnect() {} } }
  createAnalyser() {
    return { fftSize: 256, frequencyBinCount: 128, connect() {}, disconnect() {},
      getFloatTimeDomainData(a: Float32Array) { a.fill(0) },
      getByteTimeDomainData(a: Uint8Array) {
        for (let i = 0; i < a.length; i++) a[i] = loud ? (i % 2 ? 210 : 46) : (i % 2 ? 129 : 127)
      } }
  }
}
class FakeRec {
  state = 'inactive'
  ondataavailable: ((e: { data: Blob }) => void) | null = null
  onstop: (() => void) | null = null
  mimeType = 'audio/webm'
  stream: unknown
  constructor(stream: unknown) { this.stream = stream }
  start() { this.state = 'recording' }
  stop() {
    if (this.state === 'inactive') return
    this.state = 'inactive'
    this.ondataavailable?.({ data: new Blob(['x'.repeat(2048)], { type: 'audio/webm' }) })
    this.onstop?.()
  }
  requestData() {}
  addEventListener() {}
  removeEventListener() {}
  static isTypeSupported() { return true }
}

type Ev = { type: string; data: Record<string, unknown>; at: number }
let events: Ev[] = []
let srcs: string[] = []

beforeEach(() => {
  hfRef.current = null
  events = []
  srcs = []
  chimes.length = 0
  loud = false
  _resetSentChimeForTests()
  cacheSentChime(true)
  transcribe.mockReset()
  transcribe.mockResolvedValue({ text: 'Please check the deploy for me' })
  vi.spyOn(voiceRec, 'event').mockImplementation((type: string, data?: Record<string, unknown>) => {
    events.push({ type, data: data ?? {}, at: performance.now() })
  })
  vi.spyOn(voiceRec, 'snapshot').mockImplementation(() => {})
  vi.spyOn(voiceRec, 'syncMic').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(function (this: HTMLMediaElement) {
    srcs.push(this.src)
    return Promise.resolve()
  })
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {})
  vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(new ArrayBuffer(64)))))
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

async function session(run: (onSend: ReturnType<typeof vi.fn>) => Promise<void>) {
  const g = globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }
  const prevAct = g.IS_REACT_ACT_ENVIRONMENT
  g.IS_REACT_ACT_ENVIRONMENT = false
  const host = document.createElement('div')
  document.body.appendChild(host)
  const root = createRoot(host)
  const onSend = vi.fn(() => Promise.resolve())
  try {
    root.render(<HandsFreeProvider items={[]} onSend={onSend} taskNumber={4100}><Grab /></HandsFreeProvider>)
    for (let i = 0; i < 100 && !hfRef.current; i++) await sleep(10)
    hfRef.current!.startListening()
    for (let i = 0; i < 200 && hfRef.current?.state !== 'listening'; i++) await sleep(10)
    // Let the room (ambient) settle on quiet before talking.
    await sleep(600)
    await run(onSend)
  } finally {
    root.unmount()
    host.remove()
    g.IS_REACT_ACT_ENVIRONMENT = prevAct
  }
}

/** Say something, then go quiet until hands-free auto-sends it. */
async function speakThenWaitForAutoSend() {
  loud = true
  await sleep(700)
  loud = false
  for (let i = 0; i < 400 && !events.some(e => e.type === 'auto_send'); i++) await sleep(25)
  for (let i = 0; i < 100 && !events.some(e => e.type === 'send'); i++) await sleep(10)
  await sleep(100)
}

describe('the "sent" chime', () => {
  it('plays on a silence AUTO-SEND, on its own path, never on the TTS element', async () => {
    await session(async onSend => {
      await speakThenWaitForAutoSend()
      expect(events.some(e => e.type === 'auto_send'), 'auto-send never fired').toBe(true)
      expect(onSend).toHaveBeenCalledWith('Please check the deploy for me', expect.anything())
      expect(chimes.length, 'auto-send went without a chime').toBe(1)
      expect(events.find(e => e.type === 'sent_chime')?.data).toEqual({ via: 'webaudio' })
      // The TTS element is never pointed at the chime again (that is what
      // let a resuming read abort it).
      expect(srcs.some(s => s.endsWith(SENT_SRC))).toBe(false)
      expect(events.some(e => e.type === 'play_rejected' && e.data.what === 'sent_chime')).toBe(false)
    })
  }, 15_000)

  it('plays on the Send button (and so on every finishSend)', async () => {
    await session(async onSend => {
      hfRef.current!.editBuffer('Typed then sent')
      await sleep(20)
      hfRef.current!.sendNow()
      for (let i = 0; i < 100 && chimes.length === 0; i++) await sleep(10)
      expect(onSend).toHaveBeenCalledTimes(1)
      expect(chimes.length).toBe(1)
    })
  }, 10_000)

  it('stays quiet when "Play a sound when a message sends" is off', async () => {
    cacheSentChime(false)
    await session(async onSend => {
      await speakThenWaitForAutoSend()
      expect(onSend).toHaveBeenCalledTimes(1)
      expect(chimes.length).toBe(0)
    })
  }, 15_000)
})
