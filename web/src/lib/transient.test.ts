import { describe, expect, it, vi } from 'vitest'
import { ApiError } from './api'
import { isTransient, retryTransient } from './transient'

const noSleep = () => Promise.resolve()

describe('retryTransient', () => {
  it('waits out a restart (network, then 502) and returns the result', async () => {
    const fn = vi.fn()
      .mockRejectedValueOnce(new ApiError(0, 'down'))
      .mockRejectedValueOnce(new ApiError(502, 'down'))
      .mockResolvedValueOnce({ text: 'hello' })
    const onRetry = vi.fn()
    await expect(retryTransient(fn, { sleep: noSleep, onRetry })).resolves.toEqual({ text: 'hello' })
    expect(fn).toHaveBeenCalledTimes(3)
    expect(onRetry).toHaveBeenCalledTimes(2)
  })
  it('does not retry a real client error', async () => {
    const fn = vi.fn().mockRejectedValue(new ApiError(400, 'bad audio'))
    await expect(retryTransient(fn, { sleep: noSleep })).rejects.toThrow('bad audio')
    expect(fn).toHaveBeenCalledTimes(1)
  })
  it('gives up after the back-off runs out', async () => {
    const fn = vi.fn().mockRejectedValue(new ApiError(503, 'down'))
    await expect(retryTransient(fn, { sleep: noSleep, delays: [1, 1] })).rejects.toThrow()
    expect(fn).toHaveBeenCalledTimes(3)
  })
  it('stops once the session has ended', async () => {
    let alive = true
    const fn = vi.fn().mockImplementation(() => { alive = false; return Promise.reject(new ApiError(0, 'down')) })
    await expect(retryTransient(fn, { sleep: noSleep, alive: () => alive })).rejects.toThrow()
    expect(fn).toHaveBeenCalledTimes(1)
  })
  it('classifies', () => {
    expect(isTransient(new ApiError(504, 'x'))).toBe(true)
    expect(isTransient(new ApiError(401, 'x'))).toBe(false)
    expect(isTransient(new Error('x'))).toBe(false)
  })
})
