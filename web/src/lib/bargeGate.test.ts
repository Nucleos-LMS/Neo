import { describe, it, expect } from 'vitest'
import { newBargeGate, stepBargeGate, BARGE_LEARN_MS, BARGE_TRIP_MS } from './bargeGate'

function run(g: ReturnType<typeof newBargeGate>, rms: number | ((t: number) => number), ms: number, dt = 20): boolean {
  let tripped = false
  for (let t = 0; t < ms; t += dt) if (stepBargeGate(g, typeof rms === 'number' ? rms : rms(t), dt)) tripped = true
  return tripped
}
// Neo's own voice leaking back from a speaker: syllables, loud and soft.
const ownVoice = (lo: number, hi: number) => (t: number) => (Math.floor(t / 80) % 3 === 0 ? hi : lo)

describe('barge gate', () => {
  it('trips on a normal voice the old fixed 0.06 gate missed (quiet iPhone mic)', () => {
    const g = newBargeGate()
    expect(run(g, 0.01, 600)).toBe(false)
    expect(run(g, 0.04, 300)).toBe(true)
  })
  it('does not trip on its own echo residue, even a loud one', () => {
    const g = newBargeGate()
    expect(run(g, 0.03, 3000)).toBe(false)
  })
  it('never trips during the learn-in after play starts', () => {
    const g = newBargeGate()
    expect(run(g, 0.2, BARGE_LEARN_MS)).toBe(false)
  })
  it('a single syllable blip does not trip', () => {
    const g = newBargeGate()
    run(g, 0.01, 600)
    expect(run(g, 0.05, 40)).toBe(false)
  })
  it(`stops within ${BARGE_TRIP_MS}ms of sustained speech`, () => {
    const g = newBargeGate()
    run(g, 0.01, 600)
    expect(run(g, 0.05, BARGE_TRIP_MS)).toBe(true)
  })
  it('still trips in a loud room once they are clearly louder', () => {
    const g = newBargeGate()
    run(g, 0.025, 1000)
    expect(run(g, 0.1, 300)).toBe(true)
  })
  // Avery: on speaker in a car, replies cut off ~500ms in.
  it('does not trip on its own voice through a speaker (syllables up to 0.09)', () => {
    const g = newBargeGate()
    expect(run(g, ownVoice(0.02, 0.09), 8000)).toBe(false)
  })
  it('in a car (room seeded at 0.06), the road plus its own voice never trips', () => {
    const g = newBargeGate(0.06)
    expect(run(g, ownVoice(0.06, 0.11), 8000)).toBe(false)
  })
  it('in a car, a raised voice over it still stops it', () => {
    const g = newBargeGate(0.06)
    run(g, ownVoice(0.06, 0.11), 2000)
    expect(run(g, 0.24, 300)).toBe(true)
  })
})
