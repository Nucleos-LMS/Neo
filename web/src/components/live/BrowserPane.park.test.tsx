import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

// iOS kills the pane's socket whenever Safari is backgrounded.
// The server PARKS the browser for hours; the pane must reconnect on its own
// (and the server re-adopts the same tab). Only the X closes it for real.

vi.mock('../../lib/api', () => ({
  listVault: vi.fn(async () => ({ provisioned: true, entries: [] })),
  revealVaultEntry: vi.fn(),
  fetchVaultOtp: vi.fn(),
}))

import { BrowserPane } from './BrowserPane'

class FakeWS {
  static all: FakeWS[] = []
  static OPEN = 1
  static CLOSING = 2
  static CLOSED = 3
  readyState = 1
  url: string
  sent: Record<string, unknown>[] = []
  onopen: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  constructor(url: string) {
    this.url = url
    FakeWS.all.push(this)
  }
  send(s: string) {
    this.sent.push(JSON.parse(s))
  }
  close() {}
  emit(m: Record<string, unknown>) {
    act(() => this.onmessage?.({ data: JSON.stringify(m) }))
  }
  drop() {
    this.readyState = 3
    act(() => this.onclose?.())
  }
}

let visibility: DocumentVisibilityState = 'visible'
beforeEach(() => {
  FakeWS.all = []
  visibility = 'visible'
  vi.useFakeTimers({ shouldAdvanceTime: true })
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true, devices: [] }))))
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility })
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

const URL1 = 'https://checkout.microsoft.com/'

function open(onClose = () => {}) {
  render(<BrowserPane task={7} url={URL1} onClose={onClose} />)
  const ws = FakeWS.all[FakeWS.all.length - 1]
  ws.emit({ t: 'ready', where: 'server', device: '', url: URL1, control: 'you' })
  return ws
}

it('a dropped socket on a visible page reconnects by itself', async () => {
  const ws = open()
  const before = FakeWS.all.length
  ws.drop()
  await act(async () => { vi.advanceTimersByTime(1000) })
  expect(FakeWS.all.length).toBe(before + 1)
  expect(screen.queryByText(/closed/i)).toBeNull()
})

it('coming back from the background (visibilitychange) reconnects without a tap', async () => {
  const ws = open()
  visibility = 'hidden'
  ws.drop()                         // iOS killed it while Safari was away
  await act(async () => { vi.advanceTimersByTime(5000) })
  const before = FakeWS.all.length
  visibility = 'visible'
  await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
  expect(FakeWS.all.length).toBe(before + 1)
})

it('the X sends an explicit close so the server tears it down instead of parking', () => {
  const onClose = vi.fn()
  const ws = open(onClose)
  fireEvent.click(screen.getByLabelText('Close the browser'))
  expect(ws.sent).toContainEqual({ t: 'close' })
  expect(onClose).toHaveBeenCalled()
})

// Regression: a user tapped Save on the save-to-vault bar right after the
// phone came back from the background and got "That prompt expired". The
// server now keeps the pane's offer across the reconnect; the tap made while
// the socket is still down must ride the NEXT socket, not vanish.
it('a Save tapped while the socket is down is sent on the reconnect', async () => {
  const ws = open()
  ws.emit({ t: 'cred_offer', id: 'o1', action: 'save', host: 'github.com', username: 'owner', label: 'github.com' })
  visibility = 'hidden'
  ws.drop()
  const bar = screen.getByTestId('cred-offer')
  fireEvent.click(Array.from(bar.querySelectorAll('button')).find(b => b.textContent === 'Save')!)
  expect(ws.sent.filter(m => m.t === 'cred_reply')).toEqual([])
  visibility = 'visible'
  await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
  const ws2 = FakeWS.all[FakeWS.all.length - 1]
  expect(ws2).not.toBe(ws)
  act(() => ws2.onopen?.())
  expect(ws2.sent).toContainEqual({ t: 'cred_reply', id: 'o1', choice: 'save' })
})

// A saved password must be reported as saved. Regression: it WAS saved, then a
// second answer to the same prompt came back "expired" and replaced
// "Saved to the vault" on screen.
const saveBtn = () => Array.from(screen.getByTestId('cred-offer').querySelectorAll('button'))
  .find(b => /^(Save|Saving…)$/.test(b.textContent || ''))!

it('two Save taps during the reconnect gap flush as ONE cred_reply', async () => {
  const ws = open()
  ws.emit({ t: 'cred_offer', id: 'o1', action: 'save', host: 'panel.acme-hosting.example', username: 'owner', label: 'panel.acme-hosting.example' })
  visibility = 'hidden'
  ws.drop()
  fireEvent.click(saveBtn())
  await act(async () => { vi.advanceTimersByTime(16_000) })   // no answer: the bar unlocks
  fireEvent.click(saveBtn())                                     // ...and he taps again
  visibility = 'visible'
  await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
  const ws2 = FakeWS.all[FakeWS.all.length - 1]
  act(() => ws2.onopen?.())
  expect(ws2.sent.filter(m => m.t === 'cred_reply')).toEqual([{ t: 'cred_reply', id: 'o1', choice: 'save' }])
})

it('an "expired" for an offer that already saved leaves "Saved to the vault" on screen', () => {
  const ws = open()
  ws.emit({ t: 'cred_offer', id: 'o1', action: 'save', host: 'panel.acme-hosting.example', username: 'owner', label: 'panel.acme-hosting.example' })
  fireEvent.click(saveBtn())
  ws.emit({ t: 'cred_saved', id: 'o1', ok: true, choice: 'save', action: 'save', entry_id: 'entry-1', label: 'panel.acme-hosting.example' })
  ws.emit({ t: 'cred_saved', id: 'o1', ok: false, error: 'expired' })
  expect(screen.getByTestId('cred-saved').textContent).toMatch(/Saved to the vault as panel\.acme-hosting\.example/)
  expect(screen.queryByText(/expired/)).toBeNull()
})

it('cred_none clears a Save bar the server no longer backs', () => {
  const ws = open()
  ws.emit({ t: 'cred_offer', id: 'o1', action: 'save', host: 'panel.acme-hosting.example', username: 'owner', label: 'panel.acme-hosting.example' })
  expect(screen.getByTestId('cred-offer')).toBeTruthy()
  ws.emit({ t: 'cred_none' })
  expect(screen.queryByTestId('cred-offer')).toBeNull()
})

// ONE BROWSER: opened for the worker's tab, the FIRST
// socket names it (?tab=) so the server binds that very tab on its own
// browser; a later reconnect is this pane's own session and does not force it.
it('the first connect names the worker tab; a reconnect does not', async () => {
  render(<BrowserPane task={7} url={URL1} tab="E9295CA2" takeover onClose={() => {}} />)
  const first = FakeWS.all[FakeWS.all.length - 1]
  const q1 = new URL(first.url.replace(/^ws/, 'http')).searchParams
  expect(q1.get('tab')).toBe('E9295CA2')
  expect(q1.get('takeover')).toBe('1')
  first.emit({ t: 'ready', where: 'server', device: '', url: URL1, control: 'neo' })
  first.drop()
  await act(async () => { vi.advanceTimersByTime(1000) })
  const again = FakeWS.all[FakeWS.all.length - 1]
  expect(again).not.toBe(first)
  expect(new URL(again.url.replace(/^ws/, 'http')).searchParams.get('tab')).toBeNull()
})
