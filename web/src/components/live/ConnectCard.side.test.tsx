import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

// The side pane is not a second browser
// with its own device picker. It is the CONNECT_CARD's own session, and the
// card's sign-in window IS that pane: docked in the thread, or popped out to
// /app/browser. The legacy /browser-session page is never opened from here.

vi.mock('../../lib/api', () => ({
  getIntegrationStatus: vi.fn(async () => ({
    connected: false,
    actions: ['connect'],
    start_route: '/browser-session/bill',
  })),
  refreshIntegration: vi.fn(),
  disconnectIntegration: vi.fn(),
  setConnectionRuntime: vi.fn(async () => ({})),
}))

import { ConnectCard } from './ConnectCard'
import { closeBrowserPane, getBrowserPane } from '../../lib/browserPane'

const calls: { url: string; body: unknown }[] = []
let offline = false

beforeEach(() => {
  calls.length = 0
  offline = false
  closeBrowserPane()
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url: String(url), body: init?.body ? JSON.parse(String(init.body)) : null })
    if (String(url).includes('/api/desktop/status')) {
      return new Response(JSON.stringify({ ok: true, devices: [{ label: 'OwnersMBP', owned: true, bridge_ready: true, online: true }] }))
    }
    if (String(url).includes('/api/browser-connect/') && offline) {
      return new Response(JSON.stringify({ ok: false, error: 'device_offline', label: 'OwnersMBP' }))
    }
    if (String(url).includes('/api/browser-connect/')) {
      return new Response(JSON.stringify({ ok: true, url: '/browser-session/bill?runtime=OwnersMBP&task=42&cs=cs-abc' }))
    }
    return new Response('{}')
  }))
  window.history.pushState({}, '', '/app/tasks/42')
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  window.history.pushState({}, '', '/')
})

const meta = { slug: 'bill', display_name: 'BILL', mode: 'connect', default_runtime: 'OwnersMBP' }

function stubOpen() {
  const opened: string[] = []
  const fakeWin = { location: { href: '' }, closed: false, close() {}, focus() {} }
  vi.stubGlobal('open', vi.fn((u: string) => {
    opened.push(u)
    return fakeWin
  }))
  return { opened, fakeWin }
}

const connectButton = () =>
  screen.getAllByRole('button').find(b => /connect/i.test(b.textContent || '') && !b.dataset.testid)!

it('Connect in a thread opens the sign-in IN the pane: the card\'s platform, device and wizard session', async () => {
  const { opened } = stubOpen()
  render(<ConnectCard meta={meta} />)
  await screen.findByTestId('connect-open-window')
  fireEvent.click(connectButton())
  await waitFor(() => expect(getBrowserPane()).toMatchObject({ task: 42, platform: 'bill', runtime: 'OwnersMBP', cs: 'cs-abc' }))
  expect(opened).toEqual([]) // no popup, and never the legacy page
  const open = calls.find(c => c.url.includes('/api/browser-connect/bill/open'))!
  expect(open.body).toEqual({ runtime: 'OwnersMBP', task: 42, remembered: true })
})

it('"Own window" opens the SAME pane popped out at /app/browser, never /browser-session', async () => {
  const { opened, fakeWin } = stubOpen()
  render(<ConnectCard meta={meta} />)
  fireEvent.click(await screen.findByTestId('connect-open-window'))
  await waitFor(() => expect(fakeWin.location.href).not.toBe(''))
  const u = new URL(fakeWin.location.href, 'http://x')
  expect(u.pathname).toBe('/browser')
  expect(Object.fromEntries(u.searchParams)).toEqual({ task: '42', platform: 'bill', runtime: 'OwnersMBP', cs: 'cs-abc' })
  expect(opened.every(o => !o.includes('/browser-session'))).toBe(true)
  expect(getBrowserPane()).toBeNull()
})

it('an offline device opens nothing and says so', async () => {
  offline = true
  stubOpen()
  render(<ConnectCard meta={meta} />)
  await screen.findByTestId('connect-open-window')
  fireEvent.click(connectButton())
  expect(await screen.findByText(/OwnersMBP isn't reachable right now/)).toBeTruthy()
  expect(getBrowserPane()).toBeNull()
})

it('outside a thread there is nothing to dock beside: Connect pops the pane out, no Own window button', async () => {
  window.history.pushState({}, '', '/app/integrations')
  const { fakeWin } = stubOpen()
  render(<ConnectCard meta={meta} />)
  await waitFor(() => expect(calls.length).toBeGreaterThan(0))
  expect(screen.queryByTestId('connect-open-window')).toBeNull()
  fireEvent.click(connectButton())
  await waitFor(() => expect(fakeWin.location.href).toContain('/browser?'))
  expect(fakeWin.location.href).not.toContain('/browser-session')
  expect(new URL(fakeWin.location.href, 'http://x').searchParams.get('platform')).toBe('bill')
})
