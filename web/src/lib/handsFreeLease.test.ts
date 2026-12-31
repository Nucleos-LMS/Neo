import { afterEach, describe, expect, it, vi } from 'vitest'
import { _setLeaseFetcher, holdLease } from './handsFreeLease'

const flush = () => new Promise(r => setTimeout(r, 0))

afterEach(() => {
  _setLeaseFetcher(null)
  vi.useRealTimers()
})

describe('holdLease', () => {
  it('claims first, then heartbeats', async () => {
    vi.useFakeTimers()
    const calls: Array<Record<string, unknown>> = []
    _setLeaseFetcher(async b => { calls.push(b); return { owner: true } }, 'me-1')
    const release = holdLease(() => {}, 1000)
    expect(calls[0]).toEqual({ instance: 'me-1', claim: true })
    vi.advanceTimersByTime(1000)
    expect(calls[1]).toEqual({ instance: 'me-1', claim: false })
    release()
  })

  it('ends the session only on an explicit owner:false', async () => {
    vi.useFakeTimers()
    let answer: { owner?: boolean } | null = null
    _setLeaseFetcher(async () => answer, 'me-2')
    const lost = vi.fn()
    const release = holdLease(lost, 1000)
    await vi.advanceTimersByTimeAsync(3000) // offline / unknown answers
    expect(lost).not.toHaveBeenCalled()
    answer = { owner: false }
    await vi.advanceTimersByTimeAsync(1000)
    await vi.advanceTimersByTimeAsync(5000)
    expect(lost).toHaveBeenCalledTimes(1)
    release()
  })

  it('a claim from another copy on the channel stops this one', async () => {
    if (typeof BroadcastChannel !== 'function') return
    _setLeaseFetcher(async () => ({ owner: true }), 'me-3')
    const lost = vi.fn()
    const release = holdLease(lost, 60_000)
    const other = new BroadcastChannel('neo-handsfree')
    other.postMessage({ type: 'claim', instance: 'someone-else' })
    for (let i = 0; i < 20 && !lost.mock.calls.length; i++) await new Promise(r => setTimeout(r, 10))
    expect(lost).toHaveBeenCalledTimes(1)
    other.close()
    release()
    await flush()
  })
})
