import { describe, it, expect, beforeEach } from 'vitest'
import { setMicLevel, getMicLevel, resetMicLevel, subscribeMicLevel, meterFill } from './micLevel'

describe('micLevel store', () => {
  beforeEach(() => resetMicLevel())
  it('throttles notifications but peak-holds what it skipped', () => {
    let n = 0
    const off = subscribeMicLevel(() => n++)
    setMicLevel(0.1, 1000)
    setMicLevel(0.5, 1010) // throttled, held
    setMicLevel(0.05, 1020)
    expect(getMicLevel()).toBe(0.1)
    setMicLevel(0.02, 1100)
    expect(getMicLevel()).toBe(0.5)
    expect(n).toBe(2)
    off()
  })
  it('clamps junk', () => {
    setMicLevel(NaN, 5000)
    expect(getMicLevel()).toBe(0)
    setMicLevel(9, 6000)
    expect(getMicLevel()).toBe(1)
  })
  it('meterFill: silence is empty, speech fills most of it', () => {
    expect(meterFill(0)).toBe(0)
    expect(meterFill(0.06)).toBeGreaterThan(0.6)
    expect(meterFill(1)).toBe(1)
  })
})
