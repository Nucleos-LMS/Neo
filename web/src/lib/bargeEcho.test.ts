import { describe, it, expect } from 'vitest'
import { isEchoOrNoise } from './bargeEcho'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const para = 'The gate check passed. It is waiting for you to tap Approve and ship on the card already in this thread.'

describe('isEchoOrNoise', () => {
  it('empty and transcriber noise are noise', () => {
    for (const s of ['', 'Thank you.', 'you', 'Bye.', 'Bless you!', 'Mm-hmm', '[Music]']) expect(isEchoOrNoise(s, para)).toBe(true)
  })
  it("Neo's own sentence off the speaker is echo", () => {
    expect(isEchoOrNoise('waiting for you to tap approve and ship', para)).toBe(true)
    expect(isEchoOrNoise('thread', para)).toBe(true)
  })
  it('a real question is not', () => {
    expect(isEchoOrNoise('what about the other card', para)).toBe(false)
    expect(isEchoOrNoise('hey can you call Shiloh', para)).toBe(false)
    expect(isEchoOrNoise('Shiloh', para)).toBe(false)
  })
})

// Source-pinned: the provider wiring these depend on.
const src = readFileSync(join(dirname(fileURLToPath(import.meta.url)), '../components/HandsFreeProvider.tsx'), 'utf8')
describe('provider wiring', () => {
  it('seeds each read gate from the room level', () => {
    expect(src).toMatch(/bargeGateRef\.current = newBargeGate\(ambientRef\.current\.level\)/)
  })
  it('learns the room only while Neo is quiet', () => {
    expect(src).toMatch(/if \(modeRef\.current !== 'barge'\) stepAmbient\(ambientRef\.current, rms, dt\)/)
  })
  it('utterance speech/silence are room-relative', () => {
    expect(src).toMatch(/rms > speechRms\(ambientRef\.current\)/)
    expect(src).toMatch(/rms < silenceRms\(ambientRef\.current\)/)
    expect(src).not.toMatch(/SPEECH_RMS|SILENCE_RMS/)
  })
  it('the capture after a barge is judged for echo/noise and releases the floor', () => {
    expect(src).toMatch(/processUtterance\(blob, session, gen, endedAt, false, bargeCtx\)/)
    expect(src).toMatch(/isEchoOrNoise\(text, bargeCtx\.reading\)\) \{\s+floorRef\.current = false\s+return/)
  })
})
