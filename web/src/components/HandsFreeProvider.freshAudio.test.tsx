import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { useEffect } from 'react'
import { useHandsFree, type HandsFree } from '../lib/handsFree'
import { HandsFreeProvider } from './HandsFreeProvider'
import { voiceRec } from '../lib/voiceRecorder'

/**
 * CarPlay regression (Avery): after switching away from
 * Neo on CarPlay and back, the output element kept "playing" to a dead route.
 * Stop/Start reused that same element, so only quitting the app fixed it.
 * A tapped Start must get a NEW element; a start with no gesture keeps the
 * old one (the only one iOS will still let play).
 */

const hfRef: { current: HandsFree | null } = { current: null }
function Grab() {
  const hf = useHandsFree()
  useEffect(() => { hfRef.current = hf })
  return null
}

let unlockEls: HTMLMediaElement[] = []
let activation: { isActive: boolean } | undefined

beforeEach(() => {
  unlockEls = []
  hfRef.current = null
  activation = { isActive: true }
  Object.defineProperty(navigator, 'userActivation', { configurable: true, get: () => activation })
  vi.spyOn(voiceRec, 'event').mockImplementation(() => {})
  vi.spyOn(voiceRec, 'snapshot').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(function (this: HTMLMediaElement) {
    if (!(this.getAttribute('src') ?? '').startsWith('https://tts.test/')) unlockEls.push(this)
    return Promise.resolve()
  })
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {})
})
afterEach(() => {
  vi.restoreAllMocks()
  delete (navigator as unknown as { userActivation?: unknown }).userActivation
})

async function startStopStart() {
  render(
    <HandsFreeProvider items={[]} onSend={() => {}} taskNumber={3941}>
      <Grab />
    </HandsFreeProvider>,
  )
  await act(async () => { hfRef.current!.startListening() })
  await act(async () => { hfRef.current!.stop() })
  await act(async () => { hfRef.current!.startListening() })
}

describe('hands-free Start after Stop', () => {
  it('a tapped re-start plays on a brand new audio element', async () => {
    await startStopStart()
    expect(unlockEls.length).toBe(2)
    expect(unlockEls[1]).not.toBe(unlockEls[0])
  })

  it('a re-start with no live gesture keeps the old (unlocked) element', async () => {
    activation = { isActive: false }
    await startStopStart()
    expect(unlockEls.length).toBe(2)
    expect(unlockEls[1]).toBe(unlockEls[0])
  })
})
