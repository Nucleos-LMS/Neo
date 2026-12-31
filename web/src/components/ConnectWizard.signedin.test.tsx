import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

// The wizard's "I'm signed in" ran verifyConnect with no catch, so
// a failed check was an unhandled rejection and the button simply stopped
// saying "Checking…". The failure must be shown.

const method = {
  type: 'browser', slug: 'apple_developer', label: 'Sign in with a browser', detail: '',
  status: 'ready', rank: 1,
}
const sess = {
  session_id: 's1', app_id: 'apple_developer', app_name: 'Apple Developer',
  state: 'needs_human', reason: 'sign_in', message: 'Sign in to Apple Developer.',
  method, runtime: 'auto', stream_url: '/browser-session/apple_developer?cs=s1',
  ladder: [method], next_method: null, terminal: false, events: [], updated: 0,
}

vi.mock('../lib/api', () => ({
  describeConnect: vi.fn(async () => ({
    app: { id: 'apple_developer', name: 'Apple Developer', description: '', icon: '', multi_account: false },
    capabilities: [], methods: [method], chosen: method,
  })),
  getDesktopStatus: vi.fn(async () => ({ devices: [] })),
  startConnect: vi.fn(async () => sess),
  advanceConnect: vi.fn(async () => sess),
  pollConnect: vi.fn(async () => sess),
  verifyConnect: vi.fn(async () => { throw new Error('Request failed: 502 Bad Gateway') }),
  cancelConnect: vi.fn(async () => ({ ok: true })),
  fallbackConnect: vi.fn(),
  requestConnectAccess: vi.fn(),
  rotateApiKey: vi.fn(),
}))

import { ConnectWizard } from './ConnectWizard'
import { verifyConnect } from '../lib/api'

beforeEach(() => {
  vi.stubGlobal('open', vi.fn(() => ({ close() {} })))
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it("a failed check after I'm signed in is SHOWN, not swallowed", async () => {
  render(<ConnectWizard appId="apple_developer" onClose={() => {}} />)
  const connect = await screen.findByRole('button', { name: /Connect Apple Developer/ })
  await waitFor(() => expect((connect as HTMLButtonElement).disabled).toBe(false))
  fireEvent.click(connect)
  const signedIn = await screen.findByRole('button', { name: "I'm signed in" })
  fireEvent.click(signedIn)
  await waitFor(() => expect(verifyConnect).toHaveBeenCalledWith('s1'))
  expect(await screen.findByText(/502 Bad Gateway/)).toBeTruthy()
  // And the button is usable again for a retry.
  expect((screen.getByRole('button', { name: "I'm signed in" }) as HTMLButtonElement).disabled).toBe(false)
})
