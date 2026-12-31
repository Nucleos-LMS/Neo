import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

// A pane could sit on "Opening www.vendor.example..." while the server KNEW
// the device wasn't drawing (GET /api/browser-pane/<task> said
// frames_stalled). The pane never read it, and each reconnect's
// "Auto: ... (your last pick)" notice replaced
// the one streamed stall notice. The stall must be a persistent banner with
// a one-tap switch, in its own slot.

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
}

const AIR = 'Owners-MacBook-Air.local · owneruser'
const MINI = 'Owners-Mac-mini.local · owneruser'
const MSG = "Chrome on Owners-MacBook-Air.local isn't drawing any frames, so there is no picture to show."
let stalled = true

beforeEach(() => {
  FakeWS.all = []
  stalled = true
  vi.useFakeTimers({ shouldAdvanceTime: true })
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (String(url).startsWith('/api/browser-pane/12')) {
      return new Response(JSON.stringify(stalled
        ? { ok: true, open: true, runtime: 'desktop', device: AIR, frames_stalled: true,
            frames_msg: MSG, frames_alt: { device_id: 'paired-mini', label: MINI } }
        : { ok: true, open: true, runtime: 'desktop', device: MINI }))
    }
    return new Response(JSON.stringify({
      ok: true,
      devices: [
        { device_id: 'paired-air', label: AIR, online: true, bridge_ready: true },
        { device_id: 'paired-mini', label: MINI, online: true, bridge_ready: true },
      ],
    }))
  }))
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

async function openPane() {
  render(<BrowserPane task={12} url="https://www.vendor.example/" onClose={() => {}} />)
  await act(async () => { await vi.advanceTimersByTimeAsync(10) })
  return FakeWS.all[FakeWS.all.length - 1]
}

it('a stalled device shows a persistent banner, not an endless Opening', async () => {
  await openPane()
  const banner = await screen.findByTestId('pane-stall')
  expect(banner.textContent).toContain("isn't drawing")
  expect(screen.queryByText(/^Opening www\.vendor\.example/)).toBeNull()
})

it("an 'Auto: ...' notice does not overwrite the stall banner", async () => {
  const ws = await openPane()
  await screen.findByTestId('pane-stall')
  ws.emit({ t: 'notice', msg: `Auto: ${AIR} (your last pick).` })
  expect(screen.getByTestId('pane-stall').textContent).toContain("isn't drawing")
  expect(screen.getByTestId('pane-notice').textContent).toContain('Auto:')
})

it('a streamed stall notice lands in the banner slot, not the notice slot', async () => {
  stalled = false
  const ws = await openPane()
  ws.emit({ t: 'notice', msg: MSG, stall: true })
  expect(screen.getByTestId('pane-stall').textContent).toContain("isn't drawing")
  ws.emit({ t: 'notice', msg: `Auto: ${AIR} (your last pick).` })
  expect(screen.getByTestId('pane-stall').textContent).toContain("isn't drawing")
})

it('one tap switches the pane to the drawing device', async () => {
  await openPane()
  await screen.findByTestId('pane-stall')
  const before = FakeWS.all.length
  fireEvent.click(screen.getByRole('button', { name: /Switch to Owners-Mac-mini\.local/ }))
  await act(async () => { await vi.advanceTimersByTimeAsync(10) })
  expect(FakeWS.all.length).toBeGreaterThan(before)
  const last = FakeWS.all[FakeWS.all.length - 1]
  expect(new URL(last.url).searchParams.get('runtime')).toBe(MINI)
})

it('a live frame clears the banner', async () => {
  const ws = await openPane()
  await screen.findByTestId('pane-stall')
  stalled = false
  ws.emit({ t: 'frame', data: 'AAAA' })
  expect(screen.queryByTestId('pane-stall')).toBeNull()
})
