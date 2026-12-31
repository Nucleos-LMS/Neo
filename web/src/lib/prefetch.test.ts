import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'

// Background-tab prefetch loaded every open tab's
// WHOLE thread at once and the server's GIL made every other request crawl.
// These pin: tail-only fetch, has_more_before in the cache, one in flight.

type Call = { n: string; tail?: number; resolve: (v: unknown) => void; reject: (e: unknown) => void }
const calls: Call[] = []
vi.mock('./api', () => ({
  getTask: (n: string, _s?: AbortSignal, tail?: number) =>
    new Promise((resolve, reject) => { calls.push({ n, tail, resolve, reject }) }),
}))
const cache = new Map<string, unknown>()
vi.mock('./swr', () => ({
  setCached: (k: string, v: unknown) => { cache.set(k, v) },
}))

import { prefetchTaskDetail, PREFETCH_TAIL, PREFETCH_GAP_MS, _resetPrefetchForTest } from './prefetch'

const detail = (n: string, more = true) => ({
  task: { task_number: Number(n) }, messages: [{ id: 1 }], last_id: 1,
  is_live: false, has_more_before: more,
})
const flush = async () => { for (let i = 0; i < 5; i++) await Promise.resolve() }

beforeEach(() => { vi.useFakeTimers(); calls.length = 0; cache.clear(); _resetPrefetchForTest() })
afterEach(() => { vi.useRealTimers() })

describe('prefetchTaskDetail', () => {
  it('fetches a tail, the same window TaskChatPage opens with', () => {
    prefetchTaskDetail('7', { status: 'done' })
    expect(calls).toHaveLength(1)
    expect(PREFETCH_TAIL).toBe(60)
    expect(calls[0].tail).toBe(60)
  })

  it('caches has_more_before so the page can still scroll back', async () => {
    prefetchTaskDetail('7', { status: 'done' })
    calls[0].resolve(detail('7', true))
    await flush()
    expect(cache.get('task:7')).toMatchObject({ has_more_before: true, last_id: 1, is_live: false })
  })

  it('runs ONE prefetch at a time, the rest queued and spaced out', async () => {
    for (const n of ['1', '2', '3', '4']) prefetchTaskDetail(n, { status: 'done' })
    expect(calls.map(c => c.n)).toEqual(['1'])
    calls[0].resolve(detail('1'))
    await flush()
    expect(calls).toHaveLength(1) // gap before the next
    await vi.advanceTimersByTimeAsync(PREFETCH_GAP_MS)
    expect(calls.map(c => c.n)).toEqual(['1', '2'])
    calls[1].reject(new Error('boom')) // a failure still drains the queue
    await flush()
    await vi.advanceTimersByTimeAsync(PREFETCH_GAP_MS)
    expect(calls.map(c => c.n)).toEqual(['1', '2', '3'])
  })

  it('does not queue the same task twice', () => {
    prefetchTaskDetail('1', { status: 'done' })
    prefetchTaskDetail('2', { status: 'done' })
    prefetchTaskDetail('2', { status: 'working' })
    prefetchTaskDetail('1', { status: 'working' })
    expect(calls).toHaveLength(1)
  })

  it('skips a fresh, unchanged tab', async () => {
    prefetchTaskDetail('1', { status: 'done' })
    calls[0].resolve(detail('1'))
    await flush()
    await vi.advanceTimersByTimeAsync(PREFETCH_GAP_MS)
    prefetchTaskDetail('1', { status: 'done' })
    expect(calls).toHaveLength(1)
    prefetchTaskDetail('1', { status: 'working' })
    expect(calls).toHaveLength(2)
  })
})
