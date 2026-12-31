import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

// "It always switches to me driving when a browser tab is opened
// even if it's not the case." Neo held the wheel; the pane's socket came back
// (the bridge relay drops after Neo opens a window) or the pane remounted on
// the tab Neo just opened, and the pane painted "You're driving" because
// every (re)connect reset the wheel to the human. Only the server's word or
// a human tap may move it.

vi.mock('../../lib/api', async (importOriginal) => ({
  ApiError: (await importOriginal<typeof import('../../lib/api')>()).ApiError,
  runPanePilot: vi.fn(async () => ({ ok: true })),
  listVault: vi.fn(async () => ({ provisioned: true, entries: [] })),
}))

import { BrowserPane } from './BrowserPane'

class FakeWS {
  static last: FakeWS | null = null
  static OPEN = 1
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
  vi.useFakeTimers({ shouldAdvanceTime: true })
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true, devices: [] }))))
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

const PAGE = 'https://example.com/billing'
const driving = () => screen.getByRole('button', { pressed: true, name: /driving/ }).textContent || ''

it('a reconnect after Neo opens a tab keeps "Neo is driving"; only a tap hands over', async () => {
  render(<BrowserPane task={81} url={PAGE} onClose={() => {}} />)
  const ws1 = FakeWS.last!
  act(() => ws1.onopen?.())
  ws1.emit({ t: 'ready', where: 'server', device: '', url: PAGE, control: 'neo' })
  expect(driving()).toContain('Neo is driving')

  // Neo opens a tab: the strip changes and the stream re-sizes onto it.
  ws1.emit({ t: 'tabs', dev: 'server', current: 'B', tabs: [
    { id: 'A', url: PAGE, title: '', active: false, shown: false },
    { id: 'B', url: 'https://example.com/new', title: '', active: true, shown: true },
  ] })
  ws1.emit({ t: 'ready', where: 'server', device: '', url: 'https://example.com/new', control: 'neo' })
  expect(driving()).toContain('Neo is driving')

  // The socket drops (relay disconnect) and the pane reconnects on its own.
  act(() => ws1.onclose?.())
  await act(async () => {
    vi.advanceTimersByTime(1000)
  })
  const ws2 = FakeWS.last!
  expect(ws2).not.toBe(ws1)
  // Before the server answers, the pane must not claim the human took over.
  expect(driving()).toContain('Neo is driving')
  expect(ws2.sent.some(m => m.t === 'control')).toBe(false)
  act(() => ws2.onopen?.())
  ws2.emit({ t: 'ready', where: 'server', device: '', url: 'https://example.com/new', control: 'neo' })
  expect(driving()).toContain('Neo is driving')

  // The human's tap is what takes the wheel.
  fireEvent.click(screen.getByRole('button', { name: /Take over/ }))
  expect(ws2.sent).toContainEqual({ t: 'control', who: 'you' })
  expect(driving()).toContain("You're driving")
})

it('a remount of the same pane starts with the last known holder, not the human', () => {
  const first = render(<BrowserPane task={82} url={PAGE} onClose={() => {}} />)
  const ws1 = FakeWS.last!
  act(() => ws1.onopen?.())
  ws1.emit({ t: 'ready', where: 'server', device: '', url: PAGE, control: 'neo' })
  first.unmount()
  // The header button re-opens the pane on the tab Neo just opened.
  render(<BrowserPane task={82} url={PAGE} tab="B" onClose={() => {}} />)
  expect(driving()).toContain('Neo is driving')
  expect(FakeWS.last!.sent.some(m => m.t === 'control')).toBe(false)
})
