import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { onTestFinished } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const push = vi.hoisted(() => ({
  getPushState: vi.fn(),
  enablePush: vi.fn(async () => true),
  getLastPushError: vi.fn(() => null as string | null),
}))
vi.mock('../lib/push', () => push)
const api = vi.hoisted(() => ({ sendTestPush: vi.fn(async () => ({ ok: true, sent: 1 })) }))
vi.mock('../lib/api', () => api)

import { SetupChecklistCard, SetupChecklistPane } from './SetupChecklist'
import { DISMISS_KEY, HIDE_KEY } from '../lib/setupChecklist'

const MAC_UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131 Safari/537.36'
const ELECTRON_UA = MAC_UA + ' Neo/0.8.2 Electron/33.0.0'

const MAC = {
  device_id: 'd1', label: 'MacBook', owned: true, online: true, quiet: false, seconds_ago: 15,
  platform: 'darwin', version: '0.8.2', same_network: true,
  setup: { accessibility: false, screen: 'granted', full_disk: 'granted', automation_messages: 'granted',
           login_item: true, login_item_disabled: false, app_name: 'Neo', old_copies: 0 },
}

function serve(devices: object[]) {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true, devices }), { status: 200 })))
}

beforeEach(() => {
  sessionStorage.clear()
  localStorage.clear()
  push.getPushState.mockResolvedValue({ supported: true, enabled: true, subscribed: false, permission: 'default' })
  push.enablePush.mockClear()
  api.sendTestPush.mockClear()
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true, value: { getUserMedia: vi.fn(async () => ({ getTracks: () => [] })) },
  })
  Object.defineProperty(navigator, 'permissions', {
    configurable: true, value: { query: vi.fn(async () => ({ state: 'granted' })) },
  })
})
afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

const mountCard = () => render(<MemoryRouter><SetupChecklistCard /></MemoryRouter>)

it('the desktop app window shows the card with what is missing; Grant asks for push on click', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(ELECTRON_UA)
  serve([MAC])
  mountCard()
  expect(await screen.findByText('Finish setting up Neo')).toBeTruthy()
  expect(screen.getByText('Accessibility')).toBeTruthy()
  expect(screen.getByText(/use the keyboard and mouse/)).toBeTruthy()
  expect(screen.getByText('Open Settings').closest('a')?.getAttribute('href'))
    .toBe('x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility')
  // Granted items are not in the launch card.
  expect(screen.queryByText('Full Disk Access')).toBeNull()
  // A computer's launch card has no browser-notifications row: its Grant
  // did nothing visible there. Settings keeps it.
  expect(screen.queryByText('Browser notifications')).toBeNull()
  expect(screen.queryByText('Send test notification')).toBeNull()
})

it('granted but never subscribed: Settings says so with the real error and offers Retry', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(ELECTRON_UA)
  push.getPushState.mockResolvedValue({ supported: true, enabled: true, subscribed: false, permission: 'granted' })
  push.getLastPushError.mockReturnValue('subscribe: AbortError (push service error)')
  serve([MAC])
  render(<MemoryRouter><SetupChecklistPane /></MemoryRouter>)
  expect(await screen.findByText(/Last try failed: subscribe: AbortError/)).toBeTruthy()
  expect(push.enablePush).not.toHaveBeenCalled() // never on mount
  fireEvent.click(screen.getByText('Retry'))
  await waitFor(() => expect(push.enablePush).toHaveBeenCalledTimes(1))
  push.getLastPushError.mockReturnValue(null)
})

it('dismiss hides it for this launch only', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(ELECTRON_UA)
  serve([MAC])
  const { unmount } = mountCard()
  fireEvent.click(await screen.findByLabelText('Dismiss'))
  expect(screen.queryByText('Finish setting up Neo')).toBeNull()
  expect(sessionStorage.getItem(DISMISS_KEY)).toBe('1')
  unmount()
  sessionStorage.clear() // a new launch
  mountCard()
  expect(await screen.findByText('Finish setting up Neo')).toBeTruthy()
})

it('a browser tab never shows the launch card', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(MAC_UA)
  serve([MAC])
  const { container } = mountCard()
  await new Promise(r => setTimeout(r, 30))
  expect(container.textContent).toBe('')
})

it('nothing missing: no card', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(ELECTRON_UA)
  push.getPushState.mockResolvedValue({ supported: true, enabled: true, subscribed: true, permission: 'granted' })
  serve([{ ...MAC, setup: { ...MAC.setup, accessibility: true } }])
  const { container } = mountCard()
  await waitFor(() => expect(push.getPushState).toHaveBeenCalled())
  await new Promise(r => setTimeout(r, 30))
  expect(container.textContent).toBe('')
})

it('the Settings pane lists every item, says a quiet Mac is not running, and sends a test notification', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(MAC_UA)
  push.getPushState.mockResolvedValue({ supported: true, enabled: true, subscribed: true, permission: 'granted' })
  serve([{ ...MAC, online: false, quiet: true, seconds_ago: 1800 }])
  render(<MemoryRouter><SetupChecklistPane /></MemoryRouter>)
  expect(await screen.findByText("Neo isn't running on this Mac")).toBeTruthy()
  expect(screen.getByText(/MacBook last checked in 30 min ago/)).toBeTruthy()
  expect(screen.getByText('Full Disk Access')).toBeTruthy()
  fireEvent.click(screen.getByText('Send test notification'))
  await waitFor(() => expect(api.sendTestPush).toHaveBeenCalledTimes(1))
  expect(await screen.findByText(/Sent — if nothing appeared/)).toBeTruthy()
})

it('microphone Grant calls getUserMedia only on click', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(MAC_UA)
  push.getPushState.mockResolvedValue({ supported: true, enabled: false, subscribed: false, permission: 'default' })
  ;(navigator.permissions.query as ReturnType<typeof vi.fn>).mockResolvedValue({ state: 'prompt' })
  serve([])
  render(<MemoryRouter><SetupChecklistPane /></MemoryRouter>)
  const grant = await screen.findByText('Grant')
  expect(navigator.mediaDevices.getUserMedia).not.toHaveBeenCalled()
  fireEvent.click(grant)
  await waitFor(() => expect(navigator.mediaDevices.getUserMedia).toHaveBeenCalledWith({ audio: true }))
})

it("don't show again: hidden on this device across launches, and Settings can bring it back", async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(ELECTRON_UA)
  serve([MAC])
  const { unmount } = mountCard()
  fireEvent.click(await screen.findByText("Don't show this again on this device"))
  expect(screen.queryByText('Finish setting up Neo')).toBeNull()
  expect(localStorage.getItem(HIDE_KEY)).toBe('1')
  unmount()
  sessionStorage.clear() // a new launch: still hidden
  const again = mountCard()
  await new Promise(r => setTimeout(r, 30))
  expect(again.container.textContent).toBe('')
  again.unmount()
  render(<MemoryRouter><SetupChecklistPane /></MemoryRouter>)
  fireEvent.click(await screen.findByText('Show the setup card at launch again'))
  expect(localStorage.getItem(HIDE_KEY)).toBeNull()
})

it('another Mac on another network is never shown; two on one network are listed by name, never asked', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(ELECTRON_UA)
  const other = { ...MAC, device_id: 'd2', label: 'Air', same_network: false }
  serve([MAC, other])
  const { unmount } = mountCard()
  // On the network is a guess, not proof: named, never a Grant here.
  expect(await screen.findByText('Accessibility on MacBook')).toBeTruthy()
  expect(screen.queryByText(/Air/)).toBeNull()
  unmount()
  serve([MAC, { ...other, same_network: true }])
  mountCard()
  expect(await screen.findByText('Accessibility on Air')).toBeTruthy()
  expect(screen.queryByText('Which computer is this?')).toBeNull()
  expect(screen.queryByText('None of these')).toBeNull()
})

it('an iPad sees no Mac items, even with a Mac missing Full Disk Access', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(
    'Mozilla/5.0 (iPad; CPU OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148')
  serve([{ ...MAC, setup: { ...MAC.setup, full_disk: 'denied' } }])
  render(<MemoryRouter><SetupChecklistPane /></MemoryRouter>)
  await screen.findByText(/set up/)
  expect(screen.queryByText('Full Disk Access')).toBeNull()
})

it('an iPad in desktop mode (Mac UA + touch) gets no desktop-app or Mac items', async () => {
  // iPadOS Safari's default user agent says "Macintosh".
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15')
  Object.defineProperty(navigator, 'maxTouchPoints', { value: 5, configurable: true })
  onTestFinished(() => { Object.defineProperty(navigator, 'maxTouchPoints', { value: 0, configurable: true }) })
  serve([{ ...MAC, same_network: false, setup: { ...MAC.setup, full_disk: 'denied' } }])
  render(<MemoryRouter><SetupChecklistPane /></MemoryRouter>)
  await screen.findByText(/set up/)
  expect(screen.queryByText('Neo desktop app')).toBeNull()
  expect(screen.queryByText('Which computer is this?')).toBeNull()
  expect(screen.queryByText('Full Disk Access')).toBeNull()
})

it('the launch card is portaled to <body> above the panes, not inside the app tree', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(ELECTRON_UA)
  serve([MAC])
  const { container } = mountCard()
  const region = await screen.findByRole('region', { name: 'Finish setting up Neo' })
  expect(container.contains(region)).toBe(false)
  expect(region.parentElement).toBe(document.body)
  expect(region.className).toContain('z-[60]')
})

const NEW_MAC = { ...MAC, version: '0.8.7', same_network: false }
const OTHER_MAC = { ...NEW_MAC, device_id: 'd2', label: 'Air' }

function thisMacIs(self: object | null) {
  vi.stubGlobal('echo', { thisDevice: vi.fn(async () => self) })
}

it('two Macs, neither proven: no neo:// Grant anywhere, each row says which Mac to do it on', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(ELECTRON_UA)
  serve([NEW_MAC, OTHER_MAC])
  mountCard()
  expect(await screen.findByText('Accessibility on MacBook')).toBeTruthy()
  expect(screen.getByText('Accessibility on Air')).toBeTruthy()
  expect(document.querySelector('a[href^="neo://"]')).toBeNull()
  expect(screen.getAllByText(/Do this on Air: open Neo there and click Grant/).length).toBeGreaterThan(0)
})

it('the app says which Mac it is: only that Mac, with Grant; clicking it says "Asking on…" then plainly that nothing changed', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(ELECTRON_UA)
  thisMacIs({ device_id: 'd1', label: 'MacBook', hostname: 'MacBook' })
  serve([NEW_MAC, OTHER_MAC])
  mountCard()
  expect(await screen.findByText('Accessibility')).toBeTruthy()
  expect(screen.queryByText(/Air/)).toBeNull()
  const grant = document.querySelector('a[href="neo://setup?item=accessibility"]') as HTMLAnchorElement
  expect(grant).toBeTruthy()
  const fetches = (fetch as unknown as { mock: { calls: unknown[] } }).mock.calls.length
  vi.useFakeTimers()
  onTestFinished(() => { vi.useRealTimers() })
  grant.addEventListener('click', e => e.preventDefault())
  fireEvent.click(grant)
  expect(screen.getByRole('status').textContent).toBe('Asking on MacBook…')
  await vi.advanceTimersByTimeAsync(5000)
  expect((fetch as unknown as { mock: { calls: unknown[] } }).mock.calls.length).toBeGreaterThan(fetches)
  await vi.advanceTimersByTimeAsync(15000)
  expect(screen.getByRole('status').textContent).toMatch(/^Nothing has changed on MacBook yet\./)
})
