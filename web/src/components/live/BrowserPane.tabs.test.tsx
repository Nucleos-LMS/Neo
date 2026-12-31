import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

// A thread owns many tabs. The pane shows a compact strip only
// when it owns more than one; a tap switches by tab ID (never by guessing),
// x closes ONE tab. A 2nd open paints the last frame at once.

vi.mock('../../lib/api', () => ({
  ApiError: class ApiError extends Error {},
  listVault: vi.fn(async () => ({ provisioned: true, entries: [] })),
  revealVaultEntry: vi.fn(),
  fetchVaultOtp: vi.fn(),
  addVaultSite: vi.fn(),
  runPanePilot: vi.fn(),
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
}

beforeEach(() => {
  FakeWS.all = []
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true, devices: [] }))))
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const URL1 = 'https://microsoft.com/devicelogin'
const TABS = {
  t: 'tabs',
  current: 'AAAA1111',
  tabs: [
    { id: 'AAAA1111', url: URL1, title: 'Enter code', active: true, shown: true },
    { id: 'BBBB2222', url: 'https://portal.azure.com/', title: 'Azure', active: false, shown: false },
  ],
}

function open(task = 3936) {
  const r = render(<BrowserPane task={task} url={URL1} onClose={() => {}} />)
  const ws = FakeWS.all[FakeWS.all.length - 1]
  ws.emit({ t: 'ready', where: 'desktop', device: 'Mac', url: URL1, control: 'you' })
  return { ws, ...r }
}

it('one tab: no strip', () => {
  const { ws } = open()
  ws.emit({ ...TABS, tabs: TABS.tabs.slice(0, 1) })
  expect(screen.queryByTestId('pane-tabs')).toBeNull()
})

it('two tabs: a strip; a tap switches by id, x closes only that tab', () => {
  const { ws } = open()
  ws.emit(TABS)
  expect(screen.getByTestId('pane-tabs')).toBeTruthy()
  fireEvent.click(screen.getByRole('tab', { name: 'Azure' }))
  expect(ws.sent).toContainEqual({ t: 'switch_tab', id: 'BBBB2222' })
  // tapping the tab already shown sends nothing
  fireEvent.click(screen.getByRole('tab', { name: 'Enter code' }))
  expect(ws.sent.filter(m => m.t === 'switch_tab')).toHaveLength(1)
  fireEvent.click(screen.getByLabelText('Close Azure'))
  expect(ws.sent).toContainEqual({ t: 'close_tab', id: 'BBBB2222' })
  expect(ws.sent.some(m => m.t === 'close')).toBe(false) // never the whole pane
})

it('a 2nd open paints the last live frame before the socket says anything', () => {
  const first = open(4242)
  first.ws.emit({ t: 'frame', data: 'LIVEFRAME' })
  first.unmount()
  render(<BrowserPane task={4242} url={URL1} onClose={() => {}} />)
  const img = document.querySelector('img[src^="data:image/jpeg"]') as HTMLImageElement | null
  expect(img?.getAttribute('src')).toBe('data:image/jpeg;base64,LIVEFRAME')
})

it("a server-cached frame paints but is not stored as this pane's live frame", () => {
  const first = open(4343)
  first.ws.emit({ t: 'frame', data: 'CACHED', cached: true })
  first.unmount()
  render(<BrowserPane task={4343} url={URL1} onClose={() => {}} />)
  expect(document.querySelector('img[src^="data:image/jpeg"]')).toBeNull()
})
