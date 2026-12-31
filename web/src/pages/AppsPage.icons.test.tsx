/* Tiles paint their logo from cached DATA on the first frame (Avery:
 * the cache "includes last known list of apps and their status
 * and icons"), and a logo seen once is kept for the next visit. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { AppsPage } from './AppsPage'
import { clearPaintCache, notePaintUser } from '../lib/paintCache'
import { cachedIcon, rememberIcon } from '../lib/iconCache'

const ICON = '/api/org/apps/opsboard/icon?v=1.abc'
const neo = [{ slug: 'opsboard', display_name: 'Product13', kind: 'service', _icon_url: ICON, _archived: false }]

beforeEach(() => {
  localStorage.clear(); clearPaintCache(); notePaintUser('a@example.com')
  vi.spyOn(api, 'listOrgApps').mockResolvedValue(neo as never)
  vi.spyOn(api, 'getIntegrations').mockResolvedValue({ catalog: { apps: [] } } as never)
  vi.spyOn(api, 'getSkills').mockResolvedValue({ skills: [] } as never)
  vi.spyOn(api, 'getMe').mockResolvedValue({ email: 'a@example.com', role: 'owner' } as never)
  vi.spyOn(api, 'getSettings').mockResolvedValue({ settings: { pinned_apps: [] } } as never)
})
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); clearPaintCache(); localStorage.clear() })

const page = () => render(<MemoryRouter><AppsPage /></MemoryRouter>)
const anyLogo = () => Array.from(document.querySelectorAll('img')).find(i => i.src.includes('glass=1') || i.src.startsWith('data:'))

it('a cached logo paints as data on the first frame, with no network', async () => {
  rememberIcon(ICON + '&glass=1', 'data:image/svg+xml;base64,QUJD')
  const fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
  page()
  await screen.findByText('Product13')
  const img = anyLogo()
  expect(img?.getAttribute('src')).toBe('data:image/svg+xml;base64,QUJD')
  expect(fetchMock.mock.calls.map(c => String(c[0]))).not.toContain(ICON + '&glass=1')
})

it('a logo seen once is kept for the next visit', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('<svg/>', { status: 200, headers: { 'content-type': 'image/svg+xml' } })))
  page()
  await screen.findByText('Product13')
  await waitFor(() => expect(cachedIcon(ICON + '&glass=1')).toMatch(/^data:image\/svg\+xml/))
  await waitFor(() => expect(anyLogo()?.getAttribute('src')).toMatch(/^data:/))
})
