import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cachedIcon, captureIcon, rememberIcon, MAX_ICON_CHARS, MAX_ICONS } from './iconCache'
import { clearPaintCache, notePaintUser } from './paintCache'

beforeEach(() => { localStorage.clear(); clearPaintCache(); notePaintUser('a@example.com') })
afterEach(() => { vi.unstubAllGlobals() })

const URL1 = '/api/org/apps/opsboard/icon?v=1.abc&glass=1'

it('remembers an icon body per account and reads it back synchronously', () => {
  expect(cachedIcon(URL1)).toBeUndefined()
  rememberIcon(URL1, 'data:image/svg+xml;base64,AAAA')
  expect(cachedIcon(URL1)).toBe('data:image/svg+xml;base64,AAAA')
  // Another account never sees it.
  notePaintUser('b@example.com')
  expect(cachedIcon(URL1)).toBeUndefined()
  notePaintUser('a@example.com')
  expect(cachedIcon(URL1)).toBe('data:image/svg+xml;base64,AAAA')
})

it('keeps nothing oversized and drops the oldest past the cap', () => {
  rememberIcon(URL1, 'x'.repeat(MAX_ICON_CHARS + 1))
  expect(cachedIcon(URL1)).toBeUndefined()
  for (let i = 0; i < MAX_ICONS + 5; i++) rememberIcon(`/icon/${i}`, `data:${i}`)
  expect(cachedIcon('/icon/0')).toBeUndefined()
  expect(cachedIcon(`/icon/${MAX_ICONS + 4}`)).toBe(`data:${MAX_ICONS + 4}`)
})

it('captures an icon once from the network and never throws', async () => {
  const fetchMock = vi.fn(async () => new Response('<svg/>', { status: 200, headers: { 'content-type': 'image/svg+xml' } }))
  vi.stubGlobal('fetch', fetchMock)
  await Promise.all([captureIcon(URL1), captureIcon(URL1)])
  expect(fetchMock).toHaveBeenCalledTimes(1)
  expect(cachedIcon(URL1)).toMatch(/^data:image\/svg\+xml;base64,/)
  // A failing fetch is not an error.
  vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('down') }))
  await expect(captureIcon('/other')).resolves.toBeUndefined()
  expect(cachedIcon('/other')).toBeUndefined()
})
