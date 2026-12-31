import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

// One-tap sign-in + remote-control parity in the right-pane browser.
// A fake socket plays the server's half of the protocol.

// Pane Pilot: with a task, picking an entry runs the WHOLE sign-in
// server-side (POST /browser-pane/{task}/pilot); no secret reaches this
// browser. The real ApiError keeps the pane's 404/405 fallback check honest.
vi.mock('../../lib/api', async (importOriginal) => ({
  ApiError: (await importOriginal<typeof import('../../lib/api')>()).ApiError,
  runPanePilot: vi.fn(async () => ({ ok: true })),
  listVault: vi.fn(async () => ({
    provisioned: true,
    entries: [
      { id: 'ms', label: 'Work M365', kind: 'login', url: 'https://admin.microsoft.com',
        username: 'avery@org7.example', has_password: true, has_totp: false },
      { id: 'codes', label: 'MS authenticator', kind: 'login', url: 'https://login.microsoftonline.com',
        username: 'Sample trial admin', has_totp: true },
      { id: 'gh', label: 'GitHub', kind: 'login', url: 'https://github.com', username: 'owner', has_password: true },
    ],
  })),
  revealVaultEntry: vi.fn(async () => ({ entry: { username: 'avery@org7.example', password: 'pw-from-reveal' } })),
  fetchVaultOtp: vi.fn(async (id: string) => ({ code: id === 'codes' ? '654321' : '000000', period: 30, expires_in: 20 })),
}))

import { BrowserPane } from './BrowserPane'
import { fetchVaultOtp, revealVaultEntry, runPanePilot } from '../../lib/api'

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
  localStorage.clear()
  vi.mocked(runPanePilot).mockClear()
  vi.mocked(revealVaultEntry).mockClear()
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true, devices: [] }))))
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const MS = 'https://login.microsoftonline.com/common/oauth2'

async function open() {
  render(<BrowserPane task={7} url={MS} onClose={() => {}} />)
  const ws = FakeWS.last!
  ws.emit({ t: 'ready', where: 'server', device: '', url: MS, control: 'you' })
  return ws
}

it('a login field + a family match shows ONE tap that runs the whole sign-in, code included', async () => {
  const ws = await open()
  expect(screen.queryByTestId('signin-bar')).toBeNull()
  ws.emit({ t: 'login', user: true, pass: false, otp: false, chooser: false })
  const bar = await screen.findByText('Sign in as avery@org7.example')
  fireEvent.click(bar)
  // Pane Pilot runs the whole sign-in server-side for the picked entry; the
  // password never comes to this browser or onto the socket.
  await waitFor(() => expect(runPanePilot).toHaveBeenCalledWith(7, expect.objectContaining({ vault_entry_id: 'ms' })))
  expect(revealVaultEntry).not.toHaveBeenCalled()
  expect(ws.sent.some(m => m.t === 'vault_signin')).toBe(false)
  expect(localStorage.getItem('neo.pane.vault.last.microsoft')).toBe('ms')
  // The chosen entry has no authenticator: the only same-family one supplies it.
  ws.emit({ t: 'otp_wanted' })
  await waitFor(() => expect(ws.sent.find(m => m.t === 'vault_otp')).toEqual({ t: 'vault_otp', code: '654321' }))
  expect(fetchVaultOtp).toHaveBeenCalledWith('codes')
  ws.emit({ t: 'signin_result', stage: 'done', ok: true })
  expect(await screen.findByText('Signed in.')).toBeTruthy()
})

it('the pane HAS a device picker: picking a device reconnects on it', async () => {
  // The user chooses which device's browser the pane runs on; the bar is not
  // read-only.
  render(<BrowserPane task={7} url={MS} runtime="auto" onClose={() => {}} />)
  await waitFor(() => expect(FakeWS.last).toBeTruthy())
  const ws = FakeWS.last!
  act(() => ws.onopen?.())
  ws.emit({ t: 'ready', where: 'server', device: '', url: MS, control: 'you' })
  expect(new URL(ws.url, 'http://x').searchParams.get('runtime')).toBe('auto')
  const picker = screen.getByRole('combobox', { name: /Where this browser session runs/i })
  expect(screen.getByTestId('running-on').textContent).toContain('Neo cloud')
  fireEvent.change(picker, { target: { value: 'vps' } })
  await waitFor(() => expect(FakeWS.last).not.toBe(ws))
  expect(new URL(FakeWS.last!.url, 'http://x').searchParams.get('runtime')).toBe('vps')
})

it('a sign-in pane rides the CARD\'s session: same platform socket, same device, Pop out', async () => {
  const popOut = vi.fn()
  render(<BrowserPane task={7} url="" platform="bill" runtime="OwnersMBP" onClose={() => {}} onPopOut={popOut} />)
  await waitFor(() => expect(FakeWS.last).toBeTruthy())
  const u = new URL(FakeWS.last!.url, 'http://x')
  expect(u.pathname).toBe('/ws/browser-session/bill')
  expect(u.searchParams.get('runtime')).toBe('OwnersMBP')
  expect(u.searchParams.get('task')).toBe('7')
  expect(u.searchParams.get('url')).toBeNull()
  // Never the legacy /browser-session page: the pane pops itself out.
  expect(document.querySelector('a[href*="/browser-session/"]')).toBeNull()
  expect(u.searchParams.get('takeover')).toBeNull()
  const ws = FakeWS.last!
  act(() => ws.onopen?.())
  ws.emit({ t: 'ready', url: 'https://app.example.com/' })
  fireEvent.click(screen.getByTestId('pane-save-signin'))
  expect(ws.sent).toContainEqual({ t: 'save', force: false })
  fireEvent.click(screen.getByRole('button', { name: 'Pop out' }))
  expect(popOut).toHaveBeenCalledWith('https://app.example.com/')
})

it('moved to its own window: the pane stops reconnecting and offers to bring it back', async () => {
  const ws = await open()
  const n = ws.url
  ws.emit({ t: 'elsewhere', retry: false, msg: 'This browser is open in another window now.' })
  act(() => ws.onclose?.())
  expect(FakeWS.last!.url).toBe(n)
  expect(FakeWS.last).toBe(ws)
  expect(screen.getByRole('button', { name: /Bring it back here/ })).toBeTruthy()
})

it('Neo asks to drive, the human hands over, and taps stop reaching the page', async () => {
  const ws = await open()
  ws.emit({ t: 'frame', data: 'AAAA' })
  ws.emit({ t: 'control_request', why: 'open the billing page' })
  expect(screen.getByTestId('driver-ask').textContent).toContain('open the billing page')
  fireEvent.click(screen.getByRole('button', { name: /Let Neo drive/ }))
  expect(ws.sent).toContainEqual({ t: 'control', who: 'neo' })
  const kb = screen.getByLabelText('Type into the page') as HTMLInputElement
  const before = ws.sent.length
  kb.value = 'x'
  fireEvent.input(kb)
  fireEvent.keyDown(kb, { key: 'Enter' })
  expect(ws.sent.length).toBe(before)
  fireEvent.click(screen.getByRole('button', { name: /Take over/ }))
  expect(ws.sent).toContainEqual({ t: 'control', who: 'you' })
  kb.value = 'y'
  fireEvent.input(kb)
  expect(ws.sent).toContainEqual({ t: 'txt', v: 'y' })
})

it('the vault status line clears when the search changes or nothing matches', async () => {
  const ws = await open()
  ws.emit({ t: 'login', user: true, pass: false, otp: false, chooser: false })
  fireEvent.click(await screen.findByText('other'))
  const fill = await screen.findAllByRole('button', { name: 'Fill' })
  fireEvent.click(fill[0])
  await waitFor(() => expect(ws.sent.some(m => m.t === 'vault_fill')).toBe(true))
  ws.emit({ t: 'fill_result', ok: true, filled_username: true, filled_password: true })
  expect(screen.getByTestId('vault-note').textContent).toBe('Filled. Press Sign in on the page.')
  const search = screen.getByLabelText('Search the vault')
  fireEvent.change(search, { target: { value: 'git' } })
  expect(screen.queryByTestId('vault-note')).toBeNull()
  fireEvent.change(search, { target: { value: 'zzz-nothing' } })
  expect(screen.getByText('No saved logins match.')).toBeTruthy()
  expect(screen.queryByText(/Press Sign in on the page/)).toBeNull()
})
