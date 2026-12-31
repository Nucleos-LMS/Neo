import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

// Taps on a remote desktop (Avery: every tap
// raised the iPad keyboard, and double-click never worked). Harness copied from
// BrowserPane.keyboard.test.tsx.
// The phone/iPad keyboard over the right-pane browser (P1b;
// Avery: "The keyboard covers everything. It doesn't scroll up
// high enough."). jsdom has no keyboard: a fake visualViewport plays it, the
// way iOS reports one (the visual viewport shrinks, the layout one does not).
// A fake socket plays the server.

vi.mock('../../lib/api', () => ({
  listVault: vi.fn(async () => ({ provisioned: true, entries: [] })),
  revealVaultEntry: vi.fn(),
  fetchVaultOtp: vi.fn(),
}))
vi.mock('../../hooks/usePins', () => ({
  usePins: () => ({
    pins: [{ task: 7, card_id: 'c1', pinned_at: 1, url: '/app/tasks/7', available: false,
      title: 'A pinned card', message: null }],
    pin: vi.fn(), unpin: vi.fn(), isPinned: () => false, refresh: vi.fn(),
  }),
}))

import { BrowserPane } from './BrowserPane'
import { closeBrowserPane } from '../../lib/browserPane'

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

let URL_ = 'https://windows.cloud.microsoft/webclient/avd/x'

function live(ws: FakeWS) {
  ws.emit({ t: 'ready', where: 'server', device: '', url: URL_, control: 'you' })
  ws.emit({ t: 'frame', data: 'AAAA' })
  const img = screen.getByAltText(/Live browser showing/) as HTMLImageElement
  // The frame sits 100px down and is 1000px tall on screen.
  img.getBoundingClientRect = () =>
    ({ top: 100, bottom: 1100, height: 1000, left: 0, right: 800, width: 800, x: 0, y: 100 }) as DOMRect
  return img
}

async function openPane() {
  render(<BrowserPane task={7} url={URL_} onClose={() => {}} />)
  const ws = FakeWS.last!
  live(ws)
  return ws
}


function tap(img: HTMLElement, x = 400, y = 500) {
  fireEvent.touchStart(img, { touches: [{ clientX: x, clientY: y }] })
  fireEvent.touchEnd(img, { touches: [], changedTouches: [{ clientX: x, clientY: y }] })
}
const downs = (ws: FakeWS) => ws.sent.filter(m => m.t === 'm' && m.a === 'down')

it('a tap on a remote desktop page clicks but does NOT raise the keyboard', async () => {
  URL_ = 'https://windows.cloud.microsoft/webclient/avd/x'
  const ws = await openPane()
  const img = screen.getByAltText(/Live browser showing/)
  tap(img)
  expect(downs(ws)).toHaveLength(1)
  expect(document.activeElement).not.toBe(screen.getByLabelText('Type into the page'))
  // the Keyboard button raises it on purpose
  fireEvent.click(screen.getByLabelText('Keyboard'))
  expect(document.activeElement).toBe(screen.getByLabelText('Type into the page'))
})

it('a double tap sends a double-click (c: 2)', async () => {
  URL_ = 'https://windows.cloud.microsoft/webclient/avd/x'
  const ws = await openPane()
  const img = screen.getByAltText(/Live browser showing/)
  tap(img)
  tap(img, 405, 503)
  const d = downs(ws)
  expect(d).toHaveLength(2)
  expect(d[0].c).toBe(1)
  expect(d[1].c).toBe(2)
  // a third tap starts over as a single click
  tap(img)
  expect(downs(ws)[2].c).toBe(1)
})

it('two taps far apart are two single clicks', async () => {
  URL_ = 'https://windows.cloud.microsoft/webclient/avd/x'
  const ws = await openPane()
  const img = screen.getByAltText(/Live browser showing/)
  tap(img, 100, 200)
  tap(img, 600, 900)
  expect(downs(ws).map(m => m.c)).toEqual([1, 1])
})

it('on an ordinary site a tap still raises the keyboard, and there is no Keyboard button', async () => {
  URL_ = 'https://shop.example.com/checkout'
  await openPane()
  const img = screen.getByAltText(/Live browser showing/)
  tap(img)
  expect(document.activeElement).toBe(screen.getByLabelText('Type into the page'))
  expect(screen.queryByLabelText('Keyboard')).toBeNull()
})
