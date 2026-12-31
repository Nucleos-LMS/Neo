import { describe, it, expect, vi, afterEach } from 'vitest'
import { FetchTimeout, GET_MAX_IN_FLIGHT, GET_TIMEOUT_MS, getsInFlight, getsQueued, isLimited, limitedFetch } from './fetchLimit'

/** Opening one thread put ~510 GETs in flight at once. */

function deferredFetch() {
  const pending: Array<() => void> = []
  const urls: string[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn((url: string) => {
      urls.push(url)
      return new Promise<Response>(res => pending.push(() => res(new Response('{}'))))
    }),
  )
  return { pending, urls }
}

afterEach(() => vi.unstubAllGlobals())

describe('limitedFetch', () => {
  it('runs at most GET_MAX_IN_FLIGHT GETs at once and drains the rest in order', async () => {
    const { pending, urls } = deferredFetch()
    const all = Array.from({ length: 20 }, (_, i) => limitedFetch(`/api/x/${i}`))
    await Promise.resolve()
    expect(urls.length).toBe(GET_MAX_IN_FLIGHT)
    expect(getsInFlight()).toBe(GET_MAX_IN_FLIGHT)
    expect(getsQueued()).toBe(20 - GET_MAX_IN_FLIGHT)
    while (pending.length) {
      pending.shift()!()
      await new Promise(r => setTimeout(r, 0))
      expect(getsInFlight()).toBeLessThanOrEqual(GET_MAX_IN_FLIGHT)
    }
    await Promise.all(all)
    expect(urls).toEqual(Array.from({ length: 20 }, (_, i) => `/api/x/${i}`))
    expect(getsInFlight()).toBe(0)
  })

  it('never queues a write or a long-poll', async () => {
    const { pending, urls } = deferredFetch()
    const gets = Array.from({ length: GET_MAX_IN_FLIGHT }, (_, i) => limitedFetch(`/api/g/${i}`))
    await Promise.resolve()
    const post = limitedFetch('/api/tasks/1/messages', { method: 'POST', body: '{}' })
    const frame = limitedFetch('/api/devices/d/vm/frame?after=3')
    const forced = limitedFetch('/api/thing', { unlimited: true })
    await Promise.resolve()
    expect(urls).toContain('/api/tasks/1/messages')
    expect(urls).toContain('/api/devices/d/vm/frame?after=3')
    expect(urls).toContain('/api/thing')
    expect(isLimited('/api/tasks/1/card')).toBe(true)
    pending.forEach(f => f())
    await Promise.all([...gets, post, frame, forced])
  })

  it('an abort while queued gives up the place in line', async () => {
    const { pending, urls } = deferredFetch()
    const gets = Array.from({ length: GET_MAX_IN_FLIGHT }, (_, i) => limitedFetch(`/api/h/${i}`))
    const ctrl = new AbortController()
    const queued = limitedFetch('/api/h/queued', { signal: ctrl.signal })
    await Promise.resolve()
    expect(getsQueued()).toBe(1)
    ctrl.abort()
    await expect(queued).rejects.toMatchObject({ name: 'AbortError' })
    expect(getsQueued()).toBe(0)
    pending.forEach(f => f())
    await Promise.all(gets)
    expect(urls).not.toContain('/api/h/queued')
    expect(getsInFlight()).toBe(0)
  })
})

describe('limitedFetch timeouts (a hung GET froze the thread)', () => {
  it('a GET that never answers is abandoned and frees its slot', async () => {
    vi.useFakeTimers()
    try {
      vi.stubGlobal('fetch', vi.fn((_u: string, init?: RequestInit) =>
        new Promise<Response>((_res, rej) => {
          init?.signal?.addEventListener('abort', () => rej(new DOMException('Aborted', 'AbortError')))
        })))
      const p = limitedFetch('/api/tasks/1/card')
      const caught = p.catch(e => e)
      await vi.advanceTimersByTimeAsync(GET_TIMEOUT_MS)
      const e = await caught
      expect(e).toBeInstanceOf(FetchTimeout)
      expect(e).toBeInstanceOf(TypeError)
      expect(getsInFlight()).toBe(0)
    } finally {
      vi.useRealTimers()
    }
  })

  it('an unlimited call opts in with timeoutMs; the caller signal still aborts', async () => {
    vi.useFakeTimers()
    try {
      vi.stubGlobal('fetch', vi.fn((_u: string, init?: RequestInit) =>
        new Promise<Response>((_res, rej) => {
          init?.signal?.addEventListener('abort', () => rej(new DOMException('Aborted', 'AbortError')))
        })))
      const t = limitedFetch('/api/tasks/1/messages?since=5', { unlimited: true, timeoutMs: 1000 }).catch(e => e)
      await vi.advanceTimersByTimeAsync(1000)
      expect(await t).toBeInstanceOf(FetchTimeout)
      const ctl = new AbortController()
      const a = limitedFetch('/api/tasks/1/x', { signal: ctl.signal, unlimited: true, timeoutMs: 5000 }).catch(e => e)
      ctl.abort()
      const err = await a
      expect(err).not.toBeInstanceOf(FetchTimeout)
      expect((err as Error).name).toBe('AbortError')
    } finally {
      vi.useRealTimers()
    }
  })
})
