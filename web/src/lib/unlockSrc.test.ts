import { describe, expect, it } from 'vitest'
import { unlockSrc } from './unlockSrc'

describe('unlockSrc', () => {
  const SILENT = '/app/silent.wav'
  it('swaps a leftover reply for silence', () => {
    expect(unlockSrc('https://echo.example/api/tts/abc.mp3', SILENT)).toBe(SILENT)
  })
  it('loads silence on a fresh element', () => {
    expect(unlockSrc('', SILENT)).toBe(SILENT)
  })
  it('keeps an element already on the silent clip', () => {
    expect(unlockSrc('https://echo.example/app/silent.wav', SILENT)).toBeNull()
  })
})
