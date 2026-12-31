import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'

// "Use <entry> on <host> from now on?" (Avery:
// "after I select the right one, it should add it automatically... Or it
// could confirm with me"). One login, many sites: picking a login by hand on
// a site it isn't saved for offers to remember it there; once added, the
// one-tap bar offers it on that site with no hunting.

const ENTRIES = [
  { id: 'gh', label: 'GitHub', kind: 'login', url: 'https://github.com', username: 'owner',
    has_password: true, has_totp: false },
  { id: 'ms', label: 'Work M365', kind: 'login', url: 'https://admin.microsoft.com',
    username: 'avery@org7.example', has_password: true, has_totp: false },
]
// Pane Pilot: with a task, picking an entry runs the WHOLE sign-in
// server-side (POST /browser-pane/{task}/pilot); no secret reaches this
// browser. The real ApiError keeps the pane's 404/405 fallback check honest.
vi.mock('../../lib/api', async (importOriginal) => ({
  ApiError: (await importOriginal<typeof import('../../lib/api')>()).ApiError,
  runPanePilot: vi.fn(async () => ({ ok: true })),
  listVault: vi.fn(async () => ({ provisioned: true, entries: ENTRIES })),
  revealVaultEntry: vi.fn(async () => ({ entry: { username: 'owner', password: 'pw' } })),
  fetchVaultOtp: vi.fn(),
  addVaultSite: vi.fn(async (id: string, url: string) => ({
    ok: true, added: true,
    entry: { ...ENTRIES.find(e => e.id === id)!, urls: [url] },
  })),
}))

import { BrowserPane } from './BrowserPane'
import { addVaultSite, runPanePilot } from '../../lib/api'

class FakeWS {
  static last: FakeWS | null = null
  static OPEN = 1
  readyState = 1
  sent: Record<string, unknown>[] = []
  onopen: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  constructor() {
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
  vi.mocked(addVaultSite).mockClear()
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true, devices: [] }))))
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const GHE = 'https://git.acme-corp.com/login?return_to=%2Fsettings&token=ONE-TIME'

function open(url: string) {
  render(<BrowserPane task={7} url={url} onClose={() => {}} />)
  const ws = FakeWS.last!
  ws.emit({ t: 'ready', where: 'server', device: '', url, control: 'you' })
  return ws
}

async function pickFromVault(label: string, button: 'Sign in' | 'Fill' = 'Sign in') {
  fireEvent.click(screen.getByRole('button', { name: 'Sign in from vault' }))
  const row = (await screen.findByText(label)).closest('li') || (await screen.findByText(label)).parentElement!.parentElement!
  fireEvent.click(within(row as HTMLElement).getByRole('button', { name: button }))
}

it('picking a login by hand on another site asks once, and Add site saves only the origin', async () => {
  const ws = open(GHE)
  ws.emit({ t: 'login', user: true, pass: true, otp: false, chooser: false })
  // Nothing saved for this host: no one-tap guess from another site.
  expect(screen.queryByTestId('signin-bar')).toBeNull()
  await pickFromVault('GitHub')
  const prompt = await screen.findByTestId('add-site-prompt')
  expect(prompt.textContent).toContain('Use GitHub on git.acme-corp.com from now on?')
  fireEvent.click(within(prompt).getByRole('button', { name: 'Add site' }))
  await waitFor(() => expect(addVaultSite).toHaveBeenCalledWith('gh', 'https://git.acme-corp.com'))
  expect(screen.queryByTestId('add-site-prompt')).toBeNull()
  // The sign-in itself still ran (server-side, via Pane Pilot).
  expect(runPanePilot).toHaveBeenCalledWith(7, expect.objectContaining({ vault_entry_id: 'gh' }))

  // From now on the one-tap bar offers it here (the row was swapped in).
  act(() => ws.emit({ t: 'signin_result', ok: true, stage: 'done' }))
  ws.emit({ t: 'login', user: true, pass: true, otp: false, chooser: false })
  await waitFor(() => expect(screen.getByText('Sign in as owner')).toBeTruthy())
})

it('"Just this time" signs in and saves nothing', async () => {
  const ws = open(GHE)
  await pickFromVault('GitHub', 'Fill')
  const prompt = await screen.findByTestId('add-site-prompt')
  fireEvent.click(within(prompt).getByRole('button', { name: 'Just this time' }))
  expect(screen.queryByTestId('add-site-prompt')).toBeNull()
  expect(addVaultSite).not.toHaveBeenCalled()
  await waitFor(() => expect(ws.sent.some(m => m.t === 'vault_fill')).toBe(true))
})

it('a login already saved for this site (or its family) never asks', async () => {
  open('https://login.microsoftonline.com/common/oauth2')
  await pickFromVault('Work M365')
  await new Promise(r => setTimeout(r, 50))
  expect(screen.queryByTestId('add-site-prompt')).toBeNull()
})
