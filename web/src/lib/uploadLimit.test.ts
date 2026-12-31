import { afterEach, describe, expect, it } from 'vitest'
import { maxUploadMb, oversizeUploadError, setMaxUploadMb, uploadTooLargeCopy } from './uploadLimit'

const MB = 1024 * 1024

afterEach(() => setMaxUploadMb(null))

describe('uploadLimit', () => {
  it('uses the limit the server reported, not a baked-in number', () => {
    setMaxUploadMb(250)
    expect(maxUploadMb()).toBe(250)
    expect(oversizeUploadError([{ name: 'ok.mov', size: 250 * MB }])).toBeNull()
    const err = oversizeUploadError([{ name: 'big.mov', size: 251 * MB }])
    expect(err).toContain('"big.mov"')
    expect(err).toContain('250 MB upload limit')
    expect(uploadTooLargeCopy()).toContain('up to 250 MB')
  })

  it('refuses nothing client-side while the limit is unknown or bad', () => {
    for (const bad of [null, undefined, 0, -5, 'abc', NaN]) {
      setMaxUploadMb(bad)
      expect(maxUploadMb()).toBeNull()
      expect(oversizeUploadError([{ name: 'x', size: 50_000 * MB }])).toBeNull()
    }
    expect(uploadTooLargeCopy()).not.toMatch(/\d+ MB/)
  })
})
