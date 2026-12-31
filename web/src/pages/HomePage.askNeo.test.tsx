/* Every Home app card — widget, stat, launcher — has an Ask Neo button that
 * opens the viewer's ONE app-bound thread (POST /api/org/apps/{slug}/ask), the
 * same binding the app page's docked panel uses. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { AppCardTile } from './HomePage'
import { OpenTaskPanelCtx } from './home/shared'
import { clearPaintCache } from '../lib/paintCache'

const base = {
  slug: 'acme_tracker', display_name: 'Acme Tracker', kind: 'app',
  _owner: 'owner@example.com', _visibility: 'org', _shared_with: [],
}
const MODES = [
  ['stat', { ...base, dashboard: { mode: 'stat' } }],
  ['launcher', { ...base, _has_ui: false, dashboard: { mode: 'launcher' } }],
  ['widget', { ...base, _has_ui: true, dashboard: { mode: 'widget' } }],
] as const

beforeEach(() => {
  localStorage.clear(); clearPaintCache()
  vi.spyOn(api, 'mintAppUrl').mockResolvedValue({ url: 'https://acme.apps.example.com/t/T/' } as never)
  vi.spyOn(api, 'getAppCard').mockResolvedValue({ rows: [] } as never)
})
afterEach(() => { vi.restoreAllMocks(); clearPaintCache(); localStorage.clear() })

it.each(MODES)('%s card: Ask Neo opens the app-bound thread in the panel', async (_m, app) => {
  const ask = vi.spyOn(api, 'askNeoAboutApp').mockResolvedValue(
    { ok: true, slug: 'acme_tracker', task_number: 812, created: false, url: '/tasks/812' })
  const create = vi.spyOn(api, 'createTask')
  const open = vi.fn()
  render(
    <MemoryRouter>
      <OpenTaskPanelCtx.Provider value={open}>
        <AppCardTile slug="acme_tracker" app={app as never} meEmail="viewer@example.com" />
      </OpenTaskPanelCtx.Provider>
    </MemoryRouter>,
  )
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Ask Neo about Acme Tracker' }))
  })
  expect(ask).toHaveBeenCalledWith('acme_tracker')
  expect(open).toHaveBeenCalledWith({ task: 812, title: 'Ask Neo · Acme Tracker' })
  // Never a fresh one-off task: one thread per viewer per app.
  expect(create).not.toHaveBeenCalled()
})

it('the launcher body button uses the same binding', async () => {
  const ask = vi.spyOn(api, 'askNeoAboutApp').mockResolvedValue(
    { ok: true, slug: 'acme_tracker', task_number: 5, created: true, url: '/tasks/5' })
  const open = vi.fn()
  render(
    <MemoryRouter>
      <OpenTaskPanelCtx.Provider value={open}>
        <AppCardTile slug="acme_tracker" app={MODES[1][1] as never} meEmail="viewer@example.com" />
      </OpenTaskPanelCtx.Provider>
    </MemoryRouter>,
  )
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Ask Neo' })) })
  expect(ask).toHaveBeenCalledWith('acme_tracker')
  expect(open).toHaveBeenCalledWith({ task: 5, title: 'Ask Neo · Acme Tracker' })
})

/* The app's own page inside the card can ask too (lib/askNeo): prefilled,
 * never sent, only from this frame on its origin, and only after a tap. */
async function widgetCard() {
  const ask = vi.spyOn(api, 'askNeoAboutApp').mockResolvedValue(
    { ok: true, slug: 'acme_tracker', task_number: 9, created: false, url: '/tasks/9' })
  const open = vi.fn()
  const { container } = render(
    <MemoryRouter>
      <OpenTaskPanelCtx.Provider value={open}>
        <AppCardTile slug="acme_tracker" app={MODES[2][1] as never} meEmail="viewer@example.com" />
      </OpenTaskPanelCtx.Provider>
    </MemoryRouter>,
  )
  await act(async () => {})
  const frame = [...container.querySelectorAll('iframe')].find(f => f.src.startsWith('https://acme.apps.example.com'))!
  const post = (over: object = {}) => act(async () => {
    window.dispatchEvent(new MessageEvent('message', {
      data: { type: 'neo:ask', text: 'Look at row 3' },
      origin: 'https://acme.apps.example.com', source: frame.contentWindow, ...over,
    }))
  })
  return { ask, open, post }
}
const tapped = (isActive: boolean) =>
  Object.defineProperty(navigator, 'userActivation', { value: { isActive }, configurable: true })
afterEach(() => { Reflect.deleteProperty(navigator, 'userActivation') })

it("a tap inside the card's page opens Ask Neo with its question prefilled", async () => {
  tapped(true)
  const send = vi.spyOn(api, 'postMessage')
  const { ask, open, post } = await widgetCard()
  await post()
  expect(ask).toHaveBeenCalledWith('acme_tracker')
  expect(open).toHaveBeenCalledWith({ task: 9, title: 'Ask Neo · Acme Tracker' })
  expect(localStorage.getItem('echo-compose:task-9')).toBe('Look at row 3')
  expect(send).not.toHaveBeenCalled()
})

it('ignores another origin, another frame, and a page that asks without a tap', async () => {
  tapped(true)
  const { ask, post } = await widgetCard()
  await post({ origin: 'https://evil.example.com' })
  await post({ source: window })
  tapped(false)
  await post()
  expect(ask).not.toHaveBeenCalled()
})
