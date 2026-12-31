/**
 * request() already prefixes API_BASE ('/api'). A call written as
 * request('/api/...') hits /api/api/... and 404s in production — while every
 * component test that spies on the wrapper still passes. That shipped once:
 * the Ask Neo button was dead on arrival.
 */
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { askNeoAboutApp } from './api'

const here = dirname(fileURLToPath(import.meta.url))

describe('api request paths', () => {
  afterEach(() => vi.restoreAllMocks())

  it('no request() call repeats the /api prefix', () => {
    const src = readFileSync(join(here, 'api.ts'), 'utf8')
    const bad = src.match(/request(?:<[^>]*>)?\(\s*[`'"]\/api\//g) ?? []
    expect(bad).toEqual([])
  })

  it('askNeoAboutApp POSTs to /api/org/apps/<slug>/ask exactly once-prefixed', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ ok: true, slug: 'x y', task_number: 7, created: false, url: '/app/t/7' }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      }),
    )
    const r = await askNeoAboutApp('x y')
    expect(r.task_number).toBe(7)
    const [url, init] = fetchSpy.mock.calls[0]
    expect(String(url)).toBe('/api/org/apps/x%20y/ask')
    expect((init as RequestInit).method).toBe('POST')
  })
})
