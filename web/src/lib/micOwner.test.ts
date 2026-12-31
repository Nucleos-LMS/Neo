import { describe, it, expect, beforeEach, vi } from 'vitest'
import { claimMic, releaseMicOwner, micOwner, _resetMicOwner } from './micOwner'

describe('micOwner', () => {
  beforeEach(() => _resetMicOwner())

  it('starting hands-free stops the recorder', () => {
    const stopRecorder = vi.fn()
    claimMic('recorder', stopRecorder)
    claimMic('handsfree', vi.fn())
    expect(stopRecorder).toHaveBeenCalledTimes(1)
    expect(micOwner()).toBe('handsfree')
  })

  it('starting the recorder stops hands-free', () => {
    const stopHf = vi.fn()
    claimMic('handsfree', stopHf)
    claimMic('recorder', vi.fn())
    expect(stopHf).toHaveBeenCalledTimes(1)
    expect(micOwner()).toBe('recorder')
  })

  it('re-claiming by the same owner does not preempt itself', () => {
    const stopHf = vi.fn()
    claimMic('handsfree', stopHf)
    claimMic('handsfree', vi.fn())
    expect(stopHf).not.toHaveBeenCalled()
  })

  it('release only clears its own claim', () => {
    claimMic('recorder', vi.fn())
    releaseMicOwner('handsfree')
    expect(micOwner()).toBe('recorder')
    releaseMicOwner('recorder')
    expect(micOwner()).toBeNull()
  })

  it('a stale release after a takeover does not clear the new owner', () => {
    const stopRecorder = vi.fn(() => releaseMicOwner('recorder'))
    claimMic('recorder', stopRecorder)
    claimMic('handsfree', vi.fn())
    expect(micOwner()).toBe('handsfree')
  })

  it('a throwing preempt still hands over', () => {
    claimMic('recorder', () => { throw new Error('boom') })
    claimMic('handsfree', vi.fn())
    expect(micOwner()).toBe('handsfree')
  })

  it('a second hands-free instance preempts the first (two providers mounted)', () => {
    const a = {}, b = {}
    const stopA = vi.fn(() => releaseMicOwner('handsfree', a))
    claimMic('handsfree', stopA, a)
    claimMic('handsfree', vi.fn(), b)
    expect(stopA).toHaveBeenCalledTimes(1)
    // A's release on the way out did not clear B's claim
    expect(micOwner()).toBe('handsfree')
    releaseMicOwner('handsfree', b)
    expect(micOwner()).toBeNull()
  })

  it('the same instance re-claiming does not preempt itself', () => {
    const a = {}
    const stopA = vi.fn()
    claimMic('handsfree', stopA, a)
    claimMic('handsfree', vi.fn(), a)
    expect(stopA).not.toHaveBeenCalled()
  })
})
