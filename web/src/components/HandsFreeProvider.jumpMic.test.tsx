import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createRoot } from 'react-dom/client'
import { useEffect, useRef } from 'react'
import { useHandsFree, type HandsFree } from '../lib/handsFree'

vi.mock('../lib/api', async orig => ({
  ...(await orig<typeof import('../lib/api')>()),
  ttsSpeech: vi.fn(() => new Promise(() => {})),
  ttsSpeechFirst: vi.fn(() => new Promise(() => {})),
}))

import { HandsFreeProvider } from './HandsFreeProvider'
import { voiceRec } from '../lib/voiceRecorder'

/**
 * Voice jump into another thread (Avery, one thread to
 * another): the carried session arrived,
 * the carried mic came back LIVE in a microtask, and the engine sat in
 * 'waiting' for 13s. The UI said listening, nothing was captured. listen()
 * had parked for the mic, but by the time the mic resolved, stateRef had been
 * overwritten with the render's stale state, so nobody took the floor.
 * Here the mic resolves immediately, as a carried stream does.
 */
const hfRef: { current: HandsFree | null } = { current: null }
function StartOnSecondRender() {
  const hf = useHandsFree()
  const renders = useRef(0)
  const done = useRef(false)
  useEffect(() => {
    hfRef.current = hf
    if (++renders.current < 2 || done.current || !hf) return
    done.current = true
    hf.startListening()
  })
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

beforeEach(() => {
  hfRef.current = null
  vi.spyOn(voiceRec, 'event').mockImplementation(() => {})
  vi.spyOn(voiceRec, 'snapshot').mockImplementation(() => {})
  vi.spyOn(voiceRec, 'syncMic').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(() => Promise.resolve())
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {})
  const track = { readyState: 'live', muted: false, enabled: true, label: 'CarPlay', addEventListener() {}, removeEventListener() {}, stop() {}, getSettings: () => ({}) }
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

describe('a mic that lands right after listen() parked takes the floor', () => {
  it('ends up listening, not stuck waiting', async () => {
    // REAL scheduling, not act(): on a phone the carried mic's microtask runs
    // BEFORE React re-renders, which act() would hide by rendering first.
    const g = globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT?: boolean }
    const prevAct = g.IS_REACT_ACT_ENVIRONMENT
    g.IS_REACT_ACT_ENVIRONMENT = false
    const host = document.createElement('div')
    document.body.appendChild(host)
    const root = createRoot(host)
    const tree = (
      <HandsFreeProvider items={[]} onSend={() => {}} taskNumber={3940}>
        <StartOnSecondRender />
      </HandsFreeProvider>
    )
    try {
      root.render(tree)
      for (let i = 0; i < 100 && !hfRef.current; i++) await sleep(10)
      // A second commit, like the thread page re-rendering once items load.
      root.render(<HandsFreeProvider items={[]} onSend={() => {}} taskNumber={3940}><StartOnSecondRender /></HandsFreeProvider>)
      // Wait for the session, then give a stuck engine time to show itself.
      for (let i = 0; i < 200 && !hfRef.current?.active; i++) await sleep(10)
      await sleep(100)
      expect(hfRef.current?.active).toBe(true)
      expect(hfRef.current?.state).toBe('listening')
    } finally {
      root.unmount()
      host.remove()
      g.IS_REACT_ACT_ENVIRONMENT = prevAct
    }
  })
})
