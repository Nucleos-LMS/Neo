/* A widget app card has its own Refresh, and spins while a fresh view is
 * being fetched. The old view stays on screen: the frame
 * is re-navigated with a nonce, never remounted blank. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { AppCardTile } from './HomePage'
import { clearPaintCache, notePaintUser, writePaint } from '../lib/paintCache'
import { SNAPSHOT_TYPE } from '../lib/cardSnapshot'

const FRAME = 'https://ops-board.apps.echo.org7.example/t/TOK/card'
const app = {
  slug: 'sample_app', display_name: 'Product13 Support Dashboard', kind: 'service',
  _has_ui: true, _owner: 'a@example.com', _visibility: 'private', _shared_with: [],
  dashboard: { mode: 'widget', subtitle: 'Support KPIs' },
} as never

beforeEach(() => {
  localStorage.clear(); clearPaintCache(); notePaintUser('a@example.com')
  writePaint('appframe:sample_app', { url: FRAME, exp: Date.now() + 3600_000 })
  vi.spyOn(api, 'mintAppUrl').mockResolvedValue({ url: FRAME, expires_in: 3600 } as never)
})
afterEach(() => { vi.restoreAllMocks(); clearPaintCache(); localStorage.clear() })

const tile = () => render(
  <MemoryRouter><AppCardTile slug="sample_app" app={app} meEmail="a@example.com" /></MemoryRouter>,
)
const frame = () => document.querySelector('iframe[title="Product13 Support Dashboard"]') as HTMLIFrameElement

it('has a Refresh that re-navigates the same frame and spins until the app posts its view', async () => {
  tile()
  expect(frame().getAttribute('src')).toBe(FRAME)
  const btn = screen.getByRole('button', { name: /Refresh Product13/ })
  fireEvent.click(btn)
  expect(screen.getByRole('button', { name: /Refreshing Product13/ }).getAttribute('aria-busy')).toBe('true')
  expect(frame().getAttribute('src')).toBe(FRAME + '?r=1')
  expect(frame().getAttribute('src')).not.toBeNull()
  // The app's page goes quiet with fresh data: it posts its snapshot.
  await act(async () => {
    window.dispatchEvent(new MessageEvent('message', {
      data: { type: SNAPSHOT_TYPE, html: '<html><body>fresh</body></html>' },
      origin: 'https://ops-board.apps.echo.org7.example',
      source: frame().contentWindow,
    }))
  })
  expect(screen.getByRole('button', { name: /^Refresh Product13/ }).getAttribute('aria-busy')).toBe('false')
  fireEvent.click(screen.getByRole('button', { name: /^Refresh Product13/ }))
  expect(frame().getAttribute('src')).toBe(FRAME + '?r=2')
})

it('settles a beat after the document loads when the app never posts a view', async () => {
  vi.useFakeTimers()
  try {
    tile()
    fireEvent.click(screen.getByRole('button', { name: /Refresh Product13/ }))
    expect(screen.getByRole('button', { name: /Refreshing/ })).toBeTruthy()
    fireEvent.load(frame())
    await act(async () => { vi.advanceTimersByTime(1600) })
    expect(screen.getByRole('button', { name: /^Refresh Product13/ }).getAttribute('aria-busy')).toBe('false')
  } finally {
    vi.useRealTimers()
  }
})
