import { describe, it, expect } from 'vitest'
import { newAmbient, stepAmbient, speechRms, silenceRms, SPEECH_RMS, SILENCE_RMS } from './ambient'

function feed(a: ReturnType<typeof newAmbient>, rms: number | ((t: number) => number), ms: number, dt = 50) {
  for (let t = 0; t < ms; t += dt) stepAmbient(a, typeof rms === 'number' ? rms : rms(t), dt)
}

describe('ambient room level', () => {
  it('a quiet room keeps the old fixed thresholds', () => {
    const a = newAmbient()
    feed(a, 0.005, 5000)
    expect(speechRms(a)).toBe(SPEECH_RMS)
    expect(silenceRms(a)).toBe(SILENCE_RMS)
  })
  it('car / AC noise becomes silence, not endless speech', () => {
    const a = newAmbient()
    feed(a, (t) => 0.045 + 0.01 * Math.sin(t / 37), 15000)
    // Every frame of that noise is under the silence bar.
    expect(silenceRms(a)).toBeGreaterThan(0.055)
    expect(speechRms(a)).toBeGreaterThan(0.08)
  })
  it('a voice over the room does not raise the room level much', () => {
    const a = newAmbient()
    feed(a, 0.03, 10000)
    const before = a.level
    // Talking: loud syllables with gaps back to the room.
    feed(a, (t) => (Math.floor(t / 150) % 2 ? 0.2 : 0.03), 5000)
    expect(a.level).toBeLessThan(before * 1.5)
  })
  it('the room getting quieter is learned fast', () => {
    const a = newAmbient()
    feed(a, 0.06, 15000)
    feed(a, 0.005, 1500)
    expect(silenceRms(a)).toBe(SILENCE_RMS)
  })
})
