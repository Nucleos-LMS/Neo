import { describe, it, expect } from 'vitest'
import { bargeWasNoise, holdsFloor } from './floor'

const free = { speaking: false, interrupted: false, pendingUtterances: 0, buffer: '' }

describe('holdsFloor', () => {
  it('is free when nobody is talking and nothing is unsent', () => {
    expect(holdsFloor(free)).toBe(false)
  })
  it('holds mid-sentence', () => {
    expect(holdsFloor({ ...free, speaking: true })).toBe(true)
  })
  it('holds after an interruption until send', () => {
    expect(holdsFloor({ ...free, interrupted: true })).toBe(true)
  })
  it('holds while the last sentence is still transcribing', () => {
    expect(holdsFloor({ ...free, pendingUtterances: 1 })).toBe(true)
  })
  it('holds in the pause between sentences of an unsent message', () => {
    expect(holdsFloor({ ...free, buffer: 'and also the' })).toBe(true)
  })
  it('holds through a breath: voice heard under 2s ago', () => {
    expect(holdsFloor({ ...free, quietMs: 600 })).toBe(true)
  })
  it('frees after real quiet', () => {
    expect(holdsFloor({ ...free, quietMs: 2500 })).toBe(false)
  })
  it('whitespace-only buffer does not hold', () => {
    expect(holdsFloor({ ...free, buffer: '  ' })).toBe(false)
  })
})

describe('bargeWasNoise', () => {
  const barged = { ...free, interrupted: true, quietMs: 2500 }
  it('a barge that left no words, after real quiet, was noise', () => {
    expect(bargeWasNoise(barged)).toBe(true)
  })
  it('not before the quiet window: they may be drawing breath', () => {
    expect(bargeWasNoise({ ...barged, quietMs: 800 })).toBe(false)
  })
  it('not while they are talking', () => {
    expect(bargeWasNoise({ ...barged, speaking: true })).toBe(false)
  })
  it('not while what they said is transcribing', () => {
    expect(bargeWasNoise({ ...barged, pendingUtterances: 1 })).toBe(false)
  })
  it('not when words are waiting to send', () => {
    expect(bargeWasNoise({ ...barged, buffer: 'hold on' })).toBe(false)
  })
  it('only applies to an interruption', () => {
    expect(bargeWasNoise({ ...barged, interrupted: false })).toBe(false)
  })
})
