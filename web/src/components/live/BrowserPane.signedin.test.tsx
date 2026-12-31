import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

// The cyan "I'm signed in" button in the right-pane browser "did
// nothing". It sent {t:'save'} and wrote the server's answer into vaultNote,
// which only renders inside the CLOSED vault panel; a dead socket dropped the
// tap silently; and the server's one-time "can't tell" refusal had no way past
// it. Every tap must now show its outcome where the human is looking.

vi.mock('../../lib/api', async (importOriginal) => ({
  ApiError: (await importOriginal<typeof import('../../lib/api')>()).ApiError,
  runPanePilot: vi.fn(async () => ({ ok: true })),
  listVault: vi.fn(async () => ({ provisioned: true, entries: [] })),
  revealVaultEntry: vi.fn(),
  fetchVaultOtp: vi.fn(),
}))

import { BrowserPane } from './BrowserPane'

class FakeWS {
  static last: FakeWS | null = null
  static OPEN = 1
  static CLOSED = 3
  static CLOSING = 2
  readyState = 1
  url: string
  sent: Record<string, unknown>[] = []
  onopen: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  constructor(url: string) {
    this.url = url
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

beforeEach(() => {
  localStorage.clear()
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true, devices: [] }))))
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

// The real case: developer.apple.com on Avery's Mac mini over the bridge.
function open(runtime = 'ownermacmini') {
  render(<BrowserPane task={4050} url="" platform="apple_developer" runtime={runtime} onClose={() => {}} />)
  const ws = FakeWS.last!
  act(() => ws.onopen?.())
  ws.emit({ t: 'ready', where: runtime === 'server' ? 'server' : 'device', device: 'Owners-Mac-mini', url: 'https://developer.apple.com/account', control: 'you' })
  return ws
}

const note = () => screen.queryByTestId('pane-save-note')
const saves = (ws: FakeWS) => ws.sent.filter(m => m.t === 'save')

for (const runtime of ['ownermacmini', 'server']) {
  it(`[${runtime}] tap -> save sent, pending shown, then the success is visible with the thread told`, () => {
    const ws = open(runtime)
    expect(new URL(ws.url, 'http://x').pathname).toBe('/ws/browser-session/apple_developer')
    fireEvent.click(screen.getByTestId('pane-save-signin'))
    expect(saves(ws)).toEqual([{ t: 'save', force: false }])
    // Visible feedback at once, and no double-submit while it checks.
    expect(note()?.textContent).toMatch(/Checking your sign-in/)
    expect((screen.getByTestId('pane-save-signin') as HTMLButtonElement).disabled).toBe(true)
    ws.emit({ t: 'saved', ok: true, saved: ['myacinfo'], posted: true })
    expect(note()?.getAttribute('data-stage')).toBe('ok')
    expect(note()?.textContent).toMatch(/Neo is picking the task back up/)
    // The vault panel is closed: the outcome must not live only in there.
    expect(screen.queryByText(/Cards in your vault/)).toBeNull()
  })
}

it('a "can\'t tell" refusal is shown, and the NEXT tap forces the save', () => {
  const ws = open()
  fireEvent.click(screen.getByTestId('pane-save-signin'))
  ws.emit({ t: 'saved', ok: false, missing: ['login'], saved: [], can_force: true })
  expect(note()?.getAttribute('data-stage')).toBe('refused')
  expect(note()?.textContent).toMatch(/tap I'm signed in again to save it anyway/)
  expect((screen.getByTestId('pane-save-signin') as HTMLButtonElement).disabled).toBe(false)
  fireEvent.click(screen.getByTestId('pane-save-signin'))
  expect(saves(ws)).toEqual([{ t: 'save', force: false }, { t: 'save', force: true }])
})

it('a server-side capture error is shown as an error, never swallowed', () => {
  const ws = open()
  fireEvent.click(screen.getByTestId('pane-save-signin'))
  ws.emit({ t: 'saved', ok: false, error: 'capture_failed', msg: "Couldn't read the session from the browser (TimeoutError)." })
  expect(note()?.getAttribute('data-stage')).toBe('error')
  expect(note()?.getAttribute('role')).toBe('alert')
  expect(note()?.textContent).toMatch(/TimeoutError/)
})

it('saved but the thread post failed: says so instead of claiming Neo resumed', () => {
  const ws = open()
  fireEvent.click(screen.getByTestId('pane-save-signin'))
  ws.emit({ t: 'saved', ok: true, posted: false })
  expect(note()?.getAttribute('data-stage')).toBe('error')
  expect(note()?.textContent).toMatch(/could not post to this thread/)
})

it('a tap on a dead socket says so instead of doing nothing', () => {
  const ws = open()
  ws.readyState = 3
  fireEvent.click(screen.getByTestId('pane-save-signin'))
  expect(saves(ws)).toEqual([])
  expect(note()?.getAttribute('data-stage')).toBe('error')
  expect(note()?.textContent).toMatch(/isn't connected/)
})

it('no answer: the watchdog turns "Checking" into an error, it never spins forever', () => {
  vi.useFakeTimers()
  const ws = open()
  fireEvent.click(screen.getByTestId('pane-save-signin'))
  expect(saves(ws)).toHaveLength(1)
  act(() => {
    vi.advanceTimersByTime(36_000)
  })
  expect(note()?.getAttribute('data-stage')).toBe('error')
  expect(note()?.textContent).toMatch(/No answer from the browser/)
})

it('the socket drops mid-save: shown as an error', () => {
  const ws = open()
  fireEvent.click(screen.getByTestId('pane-save-signin'))
  act(() => ws.onclose?.())
  expect(note()?.textContent).toMatch(/connection dropped before Neo answered/)
})
