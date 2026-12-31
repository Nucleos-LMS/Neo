import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

// The right-pane browser on an iPhone (from Avery): the page
// shrank to a ~70px strip with the keyboard up, the thread showed through and
// stole focus (the keyboard flickered), and a swipe could not scroll the page
// while Neo drove. A fake visualViewport plays the keyboard, a fake socket the
// server. The real-browser version of these checks is
// neo/web/tests/test_mobile_pane_e2e.py.

vi.mock('../../lib/api', () => ({
  listVault: vi.fn(async () => ({ provisioned: true, entries: [] })),
  revealVaultEntry: vi.fn(),
  fetchVaultOtp: vi.fn(),
  PANE_PIN_ID: 'pane',
}))
vi.mock('../../hooks/usePins', () => ({
  usePins: () => ({ pins: [], pin: vi.fn(), unpin: vi.fn(), isPinned: () => false, refresh: vi.fn() }),
  pinBrowserPane: vi.fn(async () => {}),
}))

import { BrowserPane } from './BrowserPane'
import { PinDockFrame } from './PinDock'
import { closeBrowserPane, openBrowserPane } from '../../lib/browserPane'

class FakeWS {
  static last: FakeWS | null = null
  static OPEN = 1
  readyState = 1
  sent: Record<string, unknown>[] = []
  onopen: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  constructor() {
    FakeWS.last = this
  }
  send(s: string) {
    this.sent.push(JSON.parse(s))
  }
  close() {}
  emit(m: Record<string, unknown>) {
    act(() => this.onmessage?.({ data: JSON.stringify(m) }))
  }
}

const FULL = 844
const PHONE_W = 390
let vv: EventTarget & { height: number; offsetTop: number; width: number }

function keyboard(h: number) {
  act(() => {
    vv.height = h
    vv.dispatchEvent(new Event('resize'))
  })
}

beforeEach(() => {
  localStorage.clear()
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => new Response(JSON.stringify({ ok: true, devices: [] }))),
  )
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: FULL })
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: PHONE_W })
  vi.stubGlobal('matchMedia', (q: string) => ({
    matches: /max-width:\s*(639|1023)/.test(q),
    media: q,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  }))
  vv = Object.assign(new EventTarget(), { height: FULL, offsetTop: 0, width: PHONE_W })
  vi.stubGlobal('visualViewport', vv)
})
afterEach(() => {
  act(() => closeBrowserPane())
  cleanup()
  vi.unstubAllGlobals()
})

const URL_ = 'https://portal.vendor.example/account/login'

function live(ws: FakeWS, control: 'you' | 'neo') {
  ws.emit({ t: 'ready', where: 'server', device: '', url: URL_, control })
  ws.emit({ t: 'frame', data: 'AAAA' })
  const img = screen.getByAltText(/Live browser showing/) as HTMLImageElement
  img.getBoundingClientRect = () =>
    ({ top: 100, bottom: 900, height: 800, left: 0, right: 390, width: 390, x: 0, y: 100 }) as DOMRect
  return img
}

function typeIntoPage() {
  const input = screen.getByLabelText('Type into the page') as HTMLInputElement
  act(() => input.focus())
  keyboard(FULL - 336)
  return input
}

it('keyboard up: the pane collapses to ONE compact row above the page', () => {
  render(<BrowserPane task={7} url={URL_} onClose={() => {}} />)
  live(FakeWS.last!, 'neo')
  typeIntoPage()
  const region = screen.getByRole('region', { name: /Browser:/ })
  expect(region.dataset.paneTyping).toBe('1')
  // the compact bar is there, with Take over in it (Neo is driving)…
  const bar = screen.getByTestId('pane-kb-bar')
  expect(bar.textContent).toContain('Done typing')
  expect(screen.getByTestId('pane-kb-takeover')).toBeTruthy()
  // …and every other chrome row is gone: nav/url toolbar, Runs on, the
  // "I'm signed in" button and the status line.
  expect(screen.getByLabelText('Back').closest('div')!.className).toContain('hidden')
  expect(screen.queryByText("I'm signed in")).toBeNull()
  expect(screen.getByText(/Neo is driving/, { selector: 'p' }).className).toContain('hidden')
})

it('phone width: the long "no computer connected" note is folded away', async () => {
  render(<BrowserPane task={7} url={URL_} onClose={() => {}} />)
  live(FakeWS.last!, 'you')
  await act(async () => {
    await new Promise(r => setTimeout(r, 20))
  })
  expect(screen.queryByTestId('no-own-device')).toBeNull()
})

it('a swipe on the frame scrolls the remote page even while Neo drives', () => {
  render(<BrowserPane task={7} url={URL_} onClose={() => {}} />)
  const ws = FakeWS.last!
  const img = live(ws, 'neo')
  // jsdom has no layout: the frame's box comes from the img rect above.
  const t = (y: number) => ({ clientX: 200, clientY: y, identifier: 0, target: img })
  fireEvent.touchStart(img, { touches: [t(600)] })
  fireEvent.touchMove(img, { touches: [t(560)] })
  fireEvent.touchMove(img, { touches: [t(500)] })
  fireEvent.touchEnd(img, { touches: [] })
  const wheels = ws.sent.filter(m => m.t === 'wheel')
  expect(wheels.length).toBeGreaterThan(0)
  expect(wheels.reduce((a, m) => a + Number(m.dy), 0)).toBeGreaterThan(0)
  // a swipe is not a tap: nothing clicked
  expect(ws.sent.filter(m => m.t === 'm')).toEqual([])
})

it('the hidden input is in view and 16px, so iOS neither scrolls nor zooms to it', () => {
  render(<BrowserPane task={7} url={URL_} onClose={() => {}} />)
  live(FakeWS.last!, 'you')
  const input = screen.getByLabelText('Type into the page') as HTMLInputElement
  expect(input.className).not.toMatch(/-left-\[9999px\]/)
  expect(input.style.fontSize).toBe('16px')
  expect(document.querySelectorAll('[data-pane-kb]').length).toBe(1)
})

it('phone: the dock is an opaque top layer and the thread beneath is inert', async () => {
  render(
    <MemoryRouter initialEntries={['/tasks/7']}>
      <PinDockFrame>
        <Routes>
          <Route
            path="/tasks/:taskNumber"
            element={
              <div>
                thread <textarea aria-label="Reply in #7" />
              </div>
            }
          />
        </Routes>
      </PinDockFrame>
    </MemoryRouter>,
  )
  act(() => openBrowserPane(7, URL_))
  const aside = await screen.findByRole('complementary')
  expect(aside.className).not.toContain('glass-bar')
  expect(aside.className).toContain('bg-canvas')
  const reply = document.querySelector('textarea[aria-label="Reply in #7"]') as HTMLTextAreaElement
  const covered = reply.closest('[data-pane-covered]') as HTMLElement
  expect(covered).toBeTruthy()
  expect(covered.hasAttribute("inert")).toBe(true)
  expect(document.querySelector('[data-pane-backdrop]')).toBeTruthy()
})

// From an iOS recording: the pane was opened in a thread and
// the dock then CLOSED from the header pin button. closeDock keeps the pane
// session, and the thread stayed `inert` with no dock on screen: a drag could
// not scroll it and fell through to the app-wide pull-to-refresh instead.
it('phone: closing the dock gives the thread its touches back (not inert)', async () => {
  render(
    <MemoryRouter initialEntries={['/tasks/7']}>
      <PinDockFrame>
        <Routes>
          <Route
            path="/tasks/:taskNumber"
            element={
              <div>
                thread <textarea aria-label="Reply in #7" />
              </div>
            }
          />
        </Routes>
      </PinDockFrame>
    </MemoryRouter>,
  )
  act(() => openBrowserPane(7, URL_))
  await screen.findByRole('complementary')
  const reply = document.querySelector('textarea[aria-label="Reply in #7"]') as HTMLTextAreaElement
  expect(reply.closest('[inert]')).toBeTruthy() // open: covered, as above
  act(() => {
    window.dispatchEvent(new Event('echo:pin-dock-toggle')) // the header pin button
  })
  expect(screen.queryByRole('complementary')).toBeNull() // the dock is gone...
  expect(reply.closest('[inert]')).toBeNull() // ...and so is the cover
  expect(reply.closest('[data-pane-covered]')).toBeNull()
  expect(document.querySelector('[data-pane-backdrop]')).toBeNull()
  // re-opening covers again
  act(() => {
    window.dispatchEvent(new Event('echo:pin-dock-toggle'))
  })
  await screen.findByRole('complementary')
  expect(reply.closest('[inert]')).toBeTruthy()
})
