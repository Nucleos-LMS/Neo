import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

// The phone/iPad keyboard over the right-pane browser (P1b;
// Avery: "The keyboard covers everything. It doesn't scroll up
// high enough."). jsdom has no keyboard: a fake visualViewport plays it, the
// way iOS reports one (the visual viewport shrinks, the layout one does not).
// A fake socket plays the server.

vi.mock('../../lib/api', () => ({
  listVault: vi.fn(async () => ({ provisioned: true, entries: [] })),
  revealVaultEntry: vi.fn(),
  fetchVaultOtp: vi.fn(),
  PANE_PIN_ID: 'pane',
}))
vi.mock('../../hooks/usePins', () => ({
  usePins: () => ({
    pins: [{ task: 7, card_id: 'c1', pinned_at: 1, url: '/app/tasks/7', available: false,
      title: 'A pinned card', message: null }],
    pin: vi.fn(), unpin: vi.fn(), isPinned: () => false, refresh: vi.fn(),
  }),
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

const FULL = 1000
let vv: EventTarget & { height: number; offsetTop: number; width: number }

function keyboard(h: number, top = 0) {
  act(() => {
    vv.height = h
    vv.offsetTop = top
    vv.dispatchEvent(new Event('resize'))
  })
}

beforeEach(() => {
  localStorage.clear()
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true, devices: [] }))))
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: FULL })
  vv = Object.assign(new EventTarget(), { height: FULL, offsetTop: 0, width: 800 })
  vi.stubGlobal('visualViewport', vv)
})
afterEach(() => {
  act(() => closeBrowserPane())
  cleanup()
  vi.unstubAllGlobals()
})

const URL_ = 'https://shop.example.com/checkout'

function live(ws: FakeWS) {
  ws.emit({ t: 'ready', where: 'server', device: '', url: URL_, control: 'you' })
  ws.emit({ t: 'frame', data: 'AAAA' })
  const img = screen.getByAltText(/Live browser showing/) as HTMLImageElement
  // The frame sits 100px down and is 1000px tall on screen.
  img.getBoundingClientRect = () =>
    ({ top: 100, bottom: 1100, height: 1000, left: 0, right: 800, width: 800, x: 0, y: 100 }) as DOMRect
  return img
}

function tapIntoPage() {
  const input = screen.getByLabelText('Type into the page') as HTMLInputElement
  act(() => input.focus())
  return input
}

async function openPane() {
  render(<BrowserPane task={7} url={URL_} onClose={() => {}} />)
  const ws = FakeWS.last!
  live(ws)
  return ws
}

const reveals = (ws: FakeWS) => ws.sent.filter(m => m.t === 'reveal')

it('a field focused under the keyboard is revealed with the visible fraction of the frame', async () => {
  const ws = await openPane()
  tapIntoPage()
  keyboard(560) // the keyboard took 440px
  ws.emit({ t: 'kb', on: true })
  await waitFor(() => expect(reveals(ws).length).toBeGreaterThan(0))
  // visible bottom 560, frame top 100, frame height 1000 -> 46% still visible
  expect(reveals(ws)[0]).toEqual({ t: 'reveal', vis: 0.46 })
})

it('no keyboard (a desktop click) never asks the server to scroll', async () => {
  const ws = await openPane()
  tapIntoPage()
  ws.emit({ t: 'kb', on: true })
  await new Promise(r => setTimeout(r, 500))
  expect(reveals(ws)).toEqual([])
  expect(screen.queryByTestId('pane-kb-bar')).toBeNull()
})

it('a keyboard that rises AFTER the field reports focus still reveals it', async () => {
  const ws = await openPane()
  tapIntoPage()
  ws.emit({ t: 'kb', on: true })
  await new Promise(r => setTimeout(r, 400)) // the kb-message reveal found no keyboard
  expect(reveals(ws)).toEqual([])
  keyboard(500)
  await waitFor(() => expect(reveals(ws)).toEqual([{ t: 'reveal', vis: 0.4 }]))
})

it('typing folds the vault away, scrolls the frame in place, and shows Done / Next field', async () => {
  const ws = await openPane()
  fireEvent.click(screen.getByRole('button', { name: 'Sign in from vault' }))
  expect(screen.getByLabelText('Search the vault')).toBeTruthy()
  const input = tapIntoPage()
  keyboard(560)
  expect(screen.queryByLabelText('Search the vault')).toBeNull()
  const frame = screen.getByTestId('pane-frame')
  expect(frame.className).toContain('overflow-y-auto')
  expect(screen.getByRole('region', { name: /Browser:/ }).dataset.paneTyping).toBe('1')

  // Next field: Tab to the remote page, then reveal the next field.
  ws.sent.length = 0
  fireEvent.click(screen.getByRole('button', { name: 'Next field' }))
  expect(ws.sent[0]).toEqual({ t: 'key', k: 'Tab' })
  await waitFor(() => expect(reveals(ws).length).toBe(1))
  expect(document.activeElement).toBe(input)

  // Done typing: drop the keyboard, tell the server (it removes its spacer).
  fireEvent.click(screen.getByRole('button', { name: 'Done typing' }))
  expect(ws.sent.at(-1)).toEqual({ t: 'kb_done' })
  expect(document.activeElement).not.toBe(input)
  keyboard(FULL)
  expect(screen.queryByTestId('pane-kb-bar')).toBeNull()
  // The vault comes back as it was.
  expect(screen.getByLabelText('Search the vault')).toBeTruthy()
  expect(screen.getByTestId('pane-frame').className).toContain('overflow-hidden')
})

it('the keyboard over the vault search box does NOT fold the vault away', async () => {
  await openPane()
  fireEvent.click(screen.getByRole('button', { name: 'Sign in from vault' }))
  const search = screen.getByLabelText('Search the vault') as HTMLInputElement
  act(() => search.focus())
  keyboard(560)
  expect(screen.getByLabelText('Search the vault')).toBeTruthy()
  expect(screen.queryByTestId('pane-kb-bar')).toBeNull()
})

it('while Neo drives, a reveal is not sent', async () => {
  const ws = await openPane()
  ws.emit({ t: 'control', who: 'neo' })
  tapIntoPage()
  keyboard(560)
  ws.emit({ t: 'kb', on: true })
  await new Promise(r => setTimeout(r, 500))
  expect(reveals(ws)).toEqual([])
})

function renderDock() {
  render(
    <MemoryRouter initialEntries={['/tasks/7']}>
      <PinDockFrame>
        <Routes>
          <Route path="/tasks/:taskNumber" element={<div>thread</div>} />
        </Routes>
      </PinDockFrame>
    </MemoryRouter>,
  )
  act(() => openBrowserPane(7, URL_))
}

it('the dock shrinks to the visible viewport while typing, and the pins step aside', async () => {
  renderDock()
  const aside = await screen.findByRole('complementary')
  expect(aside.style.top).toBe('calc(var(--echo-tabbar-h, 0px) + var(--electron-titlebar, 0px))')
  expect(aside.style.height).toBe('')
  await waitFor(() => expect(FakeWS.last).toBeTruthy())
  live(FakeWS.last!)
  expect(screen.getByText('A pinned card')).toBeTruthy()

  tapIntoPage()
  keyboard(560, 40) // iOS scrolled the visual viewport 40px down
  expect(aside.style.top).toBe('calc(40px + var(--echo-tabbar-h, 0px) + var(--electron-titlebar, 0px))')
  expect(aside.style.height).toBe('calc(560px - var(--echo-tabbar-h, 0px) - var(--electron-titlebar, 0px))')
  expect(aside.style.bottom).toBe('auto')
  expect(screen.queryByText('A pinned card')).toBeNull()

  keyboard(FULL, 0)
  act(() => (document.activeElement as HTMLElement | null)?.blur())
  await waitFor(() => expect(aside.style.top).toBe('calc(var(--echo-tabbar-h, 0px) + var(--electron-titlebar, 0px))'))
  expect(screen.getByText('A pinned card')).toBeTruthy()
})

it('a field OUTSIDE the dock (the thread composer) leaves the dock alone', async () => {
  renderDock()
  const aside = await screen.findByRole('complementary')
  const composer = document.createElement('textarea')
  document.body.appendChild(composer)
  act(() => composer.focus())
  keyboard(560)
  expect(aside.style.top).toBe('calc(var(--echo-tabbar-h, 0px) + var(--electron-titlebar, 0px))')
  composer.remove()
})
