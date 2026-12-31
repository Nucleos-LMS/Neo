import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { labsBotsEnabled, resetLabsCache } from './labs'

function res(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

// A phone loaded the app during a promotion restart, /api/labs
// 502'd, and the Bots tab stayed hidden for the rest of the page load.
describe('labs flag survives a restart 502', () => {
  beforeEach(() => { resetLabsCache(); vi.useFakeTimers() })
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); resetLabsCache() })

  it('retries a 502 and reports the real answer', async () => {
    const replies = [res(502, {}), res(502, {}), res(200, { labs_bots: true })]
    const f = vi.fn(async () => replies.shift() ?? res(200, { labs_bots: true }))
    vi.stubGlobal('fetch', f)
    const p = labsBotsEnabled()
    await vi.runAllTimersAsync()
    expect(await p).toBe(true)
    expect(f).toHaveBeenCalledTimes(3)
  })

  it('does not cache a failure: the next ask goes back to the server', async () => {
    const f = vi.fn(async () => res(502, {}))
    vi.stubGlobal('fetch', f)
    const p = labsBotsEnabled()
    await vi.runAllTimersAsync()
    expect(await p).toBe(false)
    f.mockImplementation(async () => res(200, { labs_bots: true }))
    const q = labsBotsEnabled()
    await vi.runAllTimersAsync()
    expect(await q).toBe(true)
  })

  it('caches a real answer: off stays off with one request', async () => {
    const f = vi.fn(async () => res(200, { labs_bots: false }))
    vi.stubGlobal('fetch', f)
    expect(await labsBotsEnabled()).toBe(false)
    expect(await labsBotsEnabled()).toBe(false)
    expect(f).toHaveBeenCalledTimes(1)
  })
})
