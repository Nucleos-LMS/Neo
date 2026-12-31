import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { onTestFinished } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { InstallPrompt } from './InstallPrompt'

const MAC_UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15'

function serve(body: object) {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(body), { status: 200 })))
}

beforeEach(() => {
  localStorage.clear()
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(MAC_UA)
})
afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

const mount = () => render(<MemoryRouter><InstallPrompt /></MemoryRouter>)

it('a Mac gets a one-click zip download when the server has it', async () => {
  serve({ mac: true, mac_zip_arm64: 'Neo-mac-AppleSilicon.zip', mac_zip_x64: 'Neo-mac-Intel.zip' })
  mount()
  const dl = await screen.findByText('Download')
  expect(dl.closest('a')?.getAttribute('href')).toBe('/static/desktop/Neo-mac-AppleSilicon.zip')
  expect(screen.getByText('see how').getAttribute('href')).toBe('/settings/desktop')
  expect(screen.queryByText('Copy')).toBeNull()
})

it('a server with only the archive still offers the install command', async () => {
  serve({ mac: true })
  mount()
  expect(await screen.findByText('Copy')).toBeTruthy()
  expect(screen.queryByText('Download')).toBeNull()
})

it('no assets: no prompt at all', async () => {
  const f = vi.fn(async () => new Response('{}', { status: 200 }))
  vi.stubGlobal('fetch', f)
  const { container } = mount()
  await waitFor(() => expect(f).toHaveBeenCalled())
  await new Promise(r => setTimeout(r, 20))
  expect(container.textContent).toBe('')
})

// An iPad must never be offered the Mac app.
// iPadOS Safari sends a "Macintosh" user agent; touch points give it away.
const IPAD_DESKTOP_UA = MAC_UA
const IPHONE_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148'
const WIN_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36'
const ALL = { mac: true, mac_zip_arm64: 'Neo-mac-AppleSilicon.zip', win: true, win_installer: 'Neo-Setup.exe' }

it('an iPad (Mac UA + touch) gets Add to Home Screen steps, never a desktop download', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(IPAD_DESKTOP_UA)
  Object.defineProperty(navigator, 'maxTouchPoints', { value: 5, configurable: true })
  onTestFinished(() => { Object.defineProperty(navigator, 'maxTouchPoints', { value: 0, configurable: true }) })
  serve(ALL)
  mount()
  expect(await screen.findByText('Add to Home Screen')).toBeTruthy()
  expect(screen.queryByText('Download')).toBeNull()
  expect(screen.queryByText(/desktop app/i)).toBeNull()
})

it('an iPhone gets Add to Home Screen steps', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(IPHONE_UA)
  serve(ALL)
  mount()
  expect(await screen.findByText('Add to Home Screen')).toBeTruthy()
  expect(screen.queryByText('Download')).toBeNull()
})

it('already on the Home Screen (standalone): no prompt', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(IPHONE_UA)
  Object.defineProperty(navigator, 'standalone', { value: true, configurable: true })
  serve(ALL)
  mount()
  await new Promise(r => setTimeout(r, 20))
  expect(screen.queryByText('Add to Home Screen')).toBeNull()
  // @ts-expect-error test cleanup
  delete navigator.standalone
})

it('Windows gets the Windows installer, never the Mac zip', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(WIN_UA)
  serve(ALL)
  mount()
  const dl = await screen.findByText('Download')
  expect(dl.closest('a')?.getAttribute('href')).toBe('/static/desktop/Neo-Setup.exe')
})

describe('install prompt snooze', () => {
  it('a legacy permanent dismiss no longer hides the Mac download forever', async () => {
    const { isSnoozed } = await import('./InstallPrompt')
    expect(isSnoozed('1', 1_000)).toBe(false)
    expect(isSnoozed(null, 1_000)).toBe(false)
  })
  it('a snooze hides until it ends, then shows again', async () => {
    const { isSnoozed, SNOOZE_DISMISS_MS } = await import('./InstallPrompt')
    const now = 1_700_000_000_000
    expect(isSnoozed(String(now + SNOOZE_DISMISS_MS), now)).toBe(true)
    expect(isSnoozed(String(now - 1), now)).toBe(false)
  })
})

it('on a page with a composer the iPhone banner docks to the top, off the message box and mic', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(IPHONE_UA)
  serve({})
  render(
    <MemoryRouter>
      <div data-composer-row="">
        <textarea id="composer" />
      </div>
      <InstallPrompt />
    </MemoryRouter>,
  )
  await screen.findByText('Add to Home Screen')
  const card = screen.getByTestId('install-prompt')
  expect(card.className).toContain('top-0')
  expect(card.className).not.toContain('bottom-0')
})

it('without a composer the banner stays at the bottom', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(IPHONE_UA)
  serve({})
  mount()
  await screen.findByText('Add to Home Screen')
  expect(screen.getByTestId('install-prompt').className).toContain('bottom-0')
})


// Inside the native iOS app, the app is installed already.
it('inside the native iOS app: no Add to Home Screen prompt', async () => {
  const w = window as unknown as { Capacitor?: unknown }
  w.Capacitor = { isNativePlatform: () => true }
  try {
    Object.defineProperty(navigator, 'userAgent', { value: 'Mozilla/5.0 (iPad; CPU OS 18_0 like Mac OS X) AppleWebKit/605.1.15', configurable: true })
    const { render, screen } = await import('@testing-library/react')
    const { MemoryRouter } = await import('react-router-dom')
    const React = await import('react')
    render(React.createElement(MemoryRouter, null, React.createElement(InstallPrompt)))
    await new Promise(r => setTimeout(r, 20))
    expect(screen.queryByText(/Add to Home Screen/)).toBeNull()
  } finally { delete w.Capacitor }
})
