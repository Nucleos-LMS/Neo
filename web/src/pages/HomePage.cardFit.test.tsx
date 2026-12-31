/* A widget app card sizes to fit its content (Avery: "the
 * container [should] just size to fit it"). The app's page reports its
 * height; only this card's frame on its own origin is believed. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { AppCardTile } from './HomePage'
import { clearPaintCache, notePaintUser, readPaint, writePaint } from '../lib/paintCache'
import { HEIGHT_TYPE, heightKey } from '../lib/cardHeight'

const ORIGIN = 'https://anthropic-spend.apps.echo.org7.example'
const FRAME = ORIGIN + '/t/TOK/card.html'
const app = {
  slug: 'anthropic_spend', display_name: 'Anthropic Spend', kind: 'app',
  _has_ui: true, _owner: 'a@example.com', _visibility: 'private', _shared_with: [],
  dashboard: { mode: 'widget' },
} as never

beforeEach(() => {
  localStorage.clear(); clearPaintCache(); notePaintUser('a@example.com')
  writePaint('appframe:anthropic_spend', { url: FRAME, exp: Date.now() + 3600_000 })
  vi.spyOn(api, 'mintAppUrl').mockResolvedValue({ url: FRAME, expires_in: 3600 } as never)
})
afterEach(() => { vi.restoreAllMocks(); clearPaintCache(); localStorage.clear() })

const tile = () => render(
  <MemoryRouter><AppCardTile slug="anthropic_spend" app={app} meEmail="a@example.com" /></MemoryRouter>,
)
const frame = () => document.querySelector('iframe[title="Anthropic Spend"]') as HTMLIFrameElement
const box = () => document.querySelector('[data-testid="app-card-frame-box"]') as HTMLElement
const say = (data: unknown, origin = ORIGIN, source: unknown = frame().contentWindow) =>
  act(async () => {
    window.dispatchEvent(new MessageEvent('message', { data, origin, source: source as Window }))
  })

it('starts at the fixed default and sizes the box to what the page reports', async () => {
  tile()
  expect(box().style.height).toBe('354px')            // 22rem + 2px border
  await say({ type: HEIGHT_TYPE, h: 418, vh: 352 })
  expect(box().style.height).toBe('420px')
  expect(readPaint<{ h: number }>(heightKey('anthropic_spend'))?.h).toBe(418)
})

it('ignores a height from another origin or another window', async () => {
  tile()
  await say({ type: HEIGHT_TYPE, h: 900, vh: 352 }, 'https://evil.apps.echo.org7.example')
  expect(box().style.height).toBe('354px')
  await say({ type: HEIGHT_TYPE, h: 900, vh: 352 }, ORIGIN, window)
  expect(box().style.height).toBe('354px')
})

it('clamps an absurd height', async () => {
  tile()
  await say({ type: HEIGHT_TYPE, h: 50_000, vh: 352 })
  expect(box().style.height).toBe('1202px')
})

it('paints the last fitted height first on return', () => {
  writePaint(heightKey('anthropic_spend'), { h: 300 })
  tile()
  expect(box().style.height).toBe('302px')
})
