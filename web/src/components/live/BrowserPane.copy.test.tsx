import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

// Copy OUT of the right-pane browser (Avery on iPhone:
// "the in session browser copy doesn't copy into this Neo client"). The
// server forwards what the page copied as {t:'clipboard'}; the pane offers
// "Copy to this device" and never renders the text. Same harness as
// BrowserPane.paste.test.tsx.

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

async function openPane() {
  render(<BrowserPane task={7} url={URL_} onClose={() => {}} />)
  const ws = FakeWS.last!
  live(ws)
  return ws
}



const SECRET = 'xoxb-test-0000-copy-out'

function clipboard(writeText: (t: string) => Promise<void>) {
  const spy = vi.fn(writeText)
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: spy } })
  return spy
}
afterEach(() => {
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: undefined })
  vi.useRealTimers()
})

it('a copy in the page offers Copy to this device and writes the exact text on tap', async () => {
  const spy = clipboard(async () => {})
  const ws = await openPane()
  ws.emit({ t: 'clipboard', text: SECRET })
  const bar = screen.getByTestId('pane-copy-bar')
  // The secret is never on screen, only its length.
  expect(bar.textContent).not.toContain(SECRET)
  expect(bar.textContent).toContain(`${SECRET.length} characters`)
  expect(spy).not.toHaveBeenCalled()
  fireEvent.click(screen.getByTestId('pane-copy-to-device'))
  await waitFor(() => expect(spy).toHaveBeenCalledWith(SECRET))
  await waitFor(() => expect(screen.getByTestId('pane-copy-bar').textContent).toContain('Copied to this device'))
  expect(document.body.innerHTML).not.toContain(SECRET)
})

it('a refused write keeps the offer up so the tap can be retried', async () => {
  const spy = clipboard(async () => { throw new Error('NotAllowedError') })
  const ws = await openPane()
  ws.emit({ t: 'clipboard', text: SECRET })
  fireEvent.click(screen.getByTestId('pane-copy-to-device'))
  await waitFor(() => expect(spy).toHaveBeenCalled())
  expect(screen.getByTestId('pane-copy-to-device')).toBeTruthy()
})

it('dismiss drops the offer, and an empty clipboard message shows nothing', async () => {
  clipboard(async () => {})
  const ws = await openPane()
  ws.emit({ t: 'clipboard', text: '' })
  expect(screen.queryByTestId('pane-copy-bar')).toBeNull()
  ws.emit({ t: 'clipboard', text: SECRET })
  fireEvent.click(screen.getByLabelText('Dismiss'))
  expect(screen.queryByTestId('pane-copy-bar')).toBeNull()
})
