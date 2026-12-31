import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

// Paste into the right-pane browser (Avery on iPhone,
// mid Microsoft device-code sign-in: "How come I can't paste?" / "Paste in
// the pane used to work."). The pane types through a hidden off-screen input,
// and iOS only offers Paste on a long-press of a VISIBLE editable, so paste
// needs its own way in. Same harness as BrowserPane.keyboard.test.tsx.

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


const txts = (ws: FakeWS) => ws.sent.filter(m => m.t === 'txt')

function pasteEvent(el: HTMLElement, text: string) {
  const ev = new Event('paste', { bubbles: true, cancelable: true }) as Event & {
    clipboardData: { getData: (t: string) => string }
  }
  ev.clipboardData = { getData: (t: string) => (t === 'text/plain' || t === 'text' ? text : '') }
  act(() => {
    el.dispatchEvent(ev)
  })
  return ev
}

function clipboard(readText: () => Promise<string>) {
  const spy = vi.fn(readText)
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { readText: spy } })
  return spy
}
afterEach(() => {
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: undefined })
})

it('a paste event on the keyboard input sends the text exactly once, and the default insert is cancelled', async () => {
  const ws = await openPane()
  const input = tapIntoPage()
  const ev = pasteEvent(input, 'ABCD-1234\n')
  expect(ev.defaultPrevented).toBe(true)
  // The browser would insert nothing (default prevented); an input event that
  // arrives anyway with an empty field must not add a second send.
  fireEvent.input(input)
  expect(txts(ws)).toEqual([{ t: 'txt', v: 'ABCD-1234' }])
  expect(ws.sent.some(m => m.t === 'key' && m.k === 'Enter')).toBe(false)
})

it('the typing bar has a Paste button that reads the clipboard inside the tap and sends one text input', async () => {
  const read = clipboard(async () => 'hunter2\n')
  const ws = await openPane()
  tapIntoPage()
  keyboard(560)
  const btn = screen.getByRole('button', { name: 'Paste' })
  fireEvent.click(btn)
  // readText starts synchronously in the click (iOS user activation).
  expect(read).toHaveBeenCalledTimes(1)
  await waitFor(() => expect(txts(ws)).toEqual([{ t: 'txt', v: 'hunter2' }]))
  expect(ws.sent.some(m => m.t === 'key')).toBe(false)
  expect(screen.queryByTestId('pane-paste-field')).toBeNull()
})

it('a denied clipboard shows a visible long-press field with the hint; pasting there sends once and closes it', async () => {
  clipboard(async () => {
    throw new DOMException('denied', 'NotAllowedError')
  })
  const ws = await openPane()
  tapIntoPage()
  keyboard(560)
  fireEvent.click(screen.getByRole('button', { name: 'Paste' }))
  const field = (await screen.findByTestId('pane-paste-field')) as HTMLInputElement
  expect(field.placeholder).toBe('Long-press here and tap Paste')
  // Visible and in the viewport (not the off-screen hidden input), 16px text.
  expect(field.className).not.toContain('-left-[9999px]')
  expect(field.className).not.toContain('opacity-0')
  expect(field.style.fontSize).toBe('16px')
  await waitFor(() => expect(document.activeElement).toBe(field))
  expect(txts(ws)).toEqual([])
  pasteEvent(field, 'S3cret!')
  fireEvent.input(field)
  expect(txts(ws)).toEqual([{ t: 'txt', v: 'S3cret!' }])
  await waitFor(() => expect(screen.queryByTestId('pane-paste-field')).toBeNull())
})

it('no clipboard API at all falls back to the long-press field', async () => {
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: undefined })
  await openPane()
  tapIntoPage()
  keyboard(560)
  fireEvent.click(screen.getByRole('button', { name: 'Paste' }))
  expect(await screen.findByTestId('pane-paste-field')).toBeTruthy()
})

it('typed text still goes through onInput (the paste handler does not swallow typing)', async () => {
  const ws = await openPane()
  const input = tapIntoPage()
  input.value = 'a'
  fireEvent.input(input)
  expect(txts(ws)).toEqual([{ t: 'txt', v: 'a' }])
})

it('while Neo drives, a paste is not sent', async () => {
  const ws = await openPane()
  const input = tapIntoPage()
  ws.emit({ t: 'control', who: 'neo' })
  pasteEvent(input, 'nope')
  expect(txts(ws)).toEqual([])
})

it('pasted text is never logged', async () => {
  const spies = (['log', 'info', 'warn', 'error', 'debug'] as const).map(k => vi.spyOn(console, k))
  clipboard(async () => 'TOPSECRET-PASTE')
  const ws = await openPane()
  const input = tapIntoPage()
  keyboard(560)
  pasteEvent(input, 'TOPSECRET-PASTE')
  fireEvent.click(screen.getByRole('button', { name: 'Paste' }))
  await waitFor(() => expect(txts(ws).length).toBe(2))
  for (const s of spies) {
    expect(JSON.stringify(s.mock.calls)).not.toContain('TOPSECRET')
    s.mockRestore()
  }
  expect(JSON.stringify(localStorage)).not.toContain('TOPSECRET')
})
