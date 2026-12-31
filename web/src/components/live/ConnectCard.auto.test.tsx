import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

// Avery, on an Apple Developer card: the card
// READ "Auto" but sent "Owners-Mac-mini.local", a pre-desktop-0.8.0 label no
// device carried any more (it is "Owners-Mac-mini.local · ownermacmini" now).
// A <select> whose value matches no option displays its first option, so the
// picker lied and every tap 409'd "isn't reachable right now".

vi.mock('../../lib/api', () => ({
  getIntegrationStatus: vi.fn(async () => ({
    connected: true,
    actions: ['reconnect'],
    start_route: '/browser-session/apple_developer',
  })),
  refreshIntegration: vi.fn(),
  disconnectIntegration: vi.fn(),
  setConnectionRuntime: vi.fn(async () => ({})),
}))

import { ConnectCard } from './ConnectCard'
import { resolveRuntime } from './RemoteControlBar'
import { closeBrowserPane } from '../../lib/browserPane'

const MINI = 'Owners-Mac-mini.local · ownermacmini'
const AIR = 'Owners-MacBook-Air.local · owneruser'
const calls: { url: string; body: Record<string, unknown> | null }[] = []
let openReply: Record<string, unknown> = {}

beforeEach(() => {
  calls.length = 0
  openReply = { ok: true, url: '/browser-session/apple_developer?runtime=auto&task=4050' }
  closeBrowserPane()
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url: String(url), body: init?.body ? JSON.parse(String(init.body)) : null })
    if (String(url).includes('/api/desktop/status')) {
      return new Response(JSON.stringify({ ok: true, devices: [
        { label: MINI, owned: true, bridge_ready: true, online: true },
        { label: AIR, owned: true, bridge_ready: false, online: false },
      ] }))
    }
    if (String(url).includes('/api/browser-connect/')) return new Response(JSON.stringify(openReply))
    return new Response('{}')
  }))
  vi.stubGlobal('open', vi.fn(() => ({ location: { href: '' }, closed: false, close() {}, focus() {} })))
  window.history.pushState({}, '', '/app/tasks/4050')
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  window.history.pushState({}, '', '/')
})

const card = (default_runtime: string) => ({
  slug: 'apple_developer', display_name: 'Apple Developer', mode: 'reconnect', default_runtime,
})
const reauth = () =>
  screen.getAllByRole('button').find(b => /reauthorize|reconnect/i.test(b.textContent || '') && !b.dataset.testid)!
const openBody = () => calls.find(c => c.url.includes('/api/browser-connect/apple_developer/open'))!.body

it('resolveRuntime: a bare hostname maps to its one device; unknown becomes auto', () => {
  const devs = [{ label: MINI }, { label: AIR }]
  expect(resolveRuntime('Owners-Mac-mini.local', devs, true)).toBe(MINI)
  expect(resolveRuntime('Ghost-Mac.local', devs, true)).toBe('auto')
  expect(resolveRuntime(MINI, devs, true)).toBe(MINI)
  expect(resolveRuntime('Ghost-Mac.local', devs, false)).toBe('Ghost-Mac.local')
  expect(resolveRuntime('Mac.local', [{ label: 'Mac.local · a' }, { label: 'Mac.local · b' }], true)).toBe('auto')
  expect(resolveRuntime('vps', devs, true)).toBe('vps')
})

it('the stale saved label shows AND sends the real Mac mini', async () => {
  render(<ConnectCard meta={card('Owners-Mac-mini.local')} />)
  const select = (await screen.findByLabelText('Where this browser session runs')) as HTMLSelectElement
  await waitFor(() => expect(select.value).toBe(MINI))
  fireEvent.click(reauth())
  await waitFor(() => expect(openBody()).toEqual({ runtime: MINI, task: 4050, remembered: true }))
})

it('a saved device no one carries any more is Auto on screen and on the wire', async () => {
  render(<ConnectCard meta={card('OwnersMBP')} />)
  const select = (await screen.findByLabelText('Where this browser session runs')) as HTMLSelectElement
  // Wait for the device list itself, not an option count: before it loads the
  // picker already has 3 options (Auto, "OwnersMBP — not found", Neo cloud), so
  // a count gate passed early and read 'OwnersMBP' whenever /api/desktop/status
  // answered a tick late (flaked the spa gate).
  await waitFor(() => expect(screen.getAllByRole('option').some(o => o.textContent?.includes('ownermacmini'))).toBe(true))
  await waitFor(() => expect(select.value).toBe('auto'))
  expect(screen.queryByRole('option', { name: /not found/ })).toBeNull()
  fireEvent.click(reauth())
  await waitFor(() => expect(openBody()).toEqual({ runtime: 'auto', task: 4050 }))
})

it('Auto says which computer it picked and why', async () => {
  openReply = {
    ok: true, url: '/browser-session/apple_developer?runtime=auto&task=4050',
    auto: { label: MINI, why: 'you last signed in to Apple Developer here' },
  }
  render(<ConnectCard meta={card('auto')} />)
  await screen.findByLabelText('Where this browser session runs')
  fireEvent.click(reauth())
  expect(await screen.findByText(`Auto: ${MINI} (you last signed in to Apple Developer here).`)).toBeTruthy()
})

it('a deliberate pick on the card is sent as an order, not a preference', async () => {
  render(<ConnectCard meta={card('auto')} />)
  const select = await screen.findByLabelText('Where this browser session runs')
  await waitFor(() => expect(screen.getAllByRole('option').length).toBeGreaterThan(2))
  fireEvent.change(select, { target: { value: AIR } })
  fireEvent.click(reauth())
  await waitFor(() => expect(openBody()).toEqual({ runtime: AIR, task: 4050 }))
})
