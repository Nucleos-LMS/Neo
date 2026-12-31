import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { processingHint, processingLabel } from './processingHint'

const base = { active: true, hearing: false, pending: 0, interim: '' }

describe('processingHint', () => {
  it('is quiet when nothing is in flight or the mode is off', () => {
    expect(processingHint(base)).toBeNull()
    expect(processingHint({ ...base, active: false, pending: 2 })).toBeNull()
  })
  it('shows processing while an utterance transcribes with nothing on screen', () => {
    expect(processingHint({ ...base, pending: 1 })).toBe('processing')
    expect(processingHint({ ...base, pending: 1, hearing: true })).toBe('processing')
    expect(processingLabel('processing')).toBe('Processing…')
  })
  it('shows hearing when speech is captured but no live words come back', () => {
    expect(processingHint({ ...base, hearing: true })).toBe('hearing')
    expect(processingLabel('hearing')).toBe('Hearing you…')
  })
  it('live words on screen are the proof — no hint over them', () => {
    expect(processingHint({ ...base, hearing: true, pending: 1, interim: 'hello' })).toBeNull()
  })
})

describe('HandsFreeProvider wiring (source-pinned)', () => {
  // The provider has no harness; these pin the two lines the dead-zone fix
  // rests on (handoff from an earlier task).
  const src = readFileSync(resolve(__dirname, '../components/HandsFreeProvider.tsx'), 'utf8')
  it('speak() salvages captured speech before discarding the capture', () => {
    const start = src.indexOf('const speak = useCallback(')
    const body = src.slice(start, src.indexOf('const play = ', start))
    const salvage = body.search(/if \(modeRef\.current === 'utterance' && sawSpeechRef\.current\) salvageCapture\(\)/)
    expect(salvage).toBeGreaterThan(0)
    expect(salvage).toBeLessThan(body.indexOf('discardCapture()'))
  })
  it('publishes hearing + pending to the composer', () => {
    expect(src).toMatch(/if \(!sawSpeechRef\.current\) setHearing\(true\)/)
    expect(src).toMatch(/setPending\(pendingUttRef\.current \+= 1\)/)
    expect(src).toMatch(/\n\s+hearing,\n\s+pending,\n/)
  })
})
