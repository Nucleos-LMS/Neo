import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

// One connect sheet. Pick -> what you are allowing -> sign in.
// Fictional apps only.

const method = { type: 'oauth', slug: 'acme_mail', label: 'Sign in', detail: '', status: 'available', rank: 1 }
const describe = vi.fn()

vi.mock('../lib/api', () => ({
  connectCatalog: vi.fn(async () => ({
    total: 2,
    apps: [
      { id: 'acme_mail', name: 'Acme Mail', description: 'Mail and calendar', icon: '', connected: false, accounts: 0, not_yet_tested: true },
      { id: 'bolt_chat', name: 'Bolt Chat', description: 'Team chat', icon: '', connected: true, accounts: 1 },
    ],
  })),
  describeConnect: (...a: unknown[]) => describe(...a),
  getDesktopStatus: vi.fn(async () => ({ devices: [] })),
  startConnect: vi.fn(),
  advanceConnect: vi.fn(),
  pollConnect: vi.fn(),
  verifyConnect: vi.fn(),
  cancelConnect: vi.fn(async () => ({ ok: true })),
  fallbackConnect: vi.fn(),
  requestConnectAccess: vi.fn(async () => ({ approvers: [{ name: 'Pat Admin', email: 'pat@example.test' }] })),
  rotateApiKey: vi.fn(),
}))

import { ConnectSheet } from './ConnectSheet'
import { requestConnectAccess, startConnect } from '../lib/api'

const app = { id: 'acme_mail', name: 'Acme Mail', description: 'Mail and calendar', icon: '', multi_account: false }

beforeEach(() => { describe.mockReset() })
afterEach(() => { cleanup(); vi.clearAllMocks() })

it('pick -> access lines in plain words -> back to the list', async () => {
  describe.mockResolvedValue({
    app, capabilities: ['Category copy that must NOT show'], methods: [method], chosen: method,
    provider: 'microsoft', provider_ready: true,
    access: [{ sentence: 'Read your email', group: 'mail', writes: false, sensitive: false }],
  })
  render(<ConnectSheet onClose={() => {}} />)
  const tiles = await screen.findByTestId('connect-tiles')
  // connected first
  expect(tiles.textContent!.indexOf('Bolt Chat')).toBeLessThan(tiles.textContent!.indexOf('Acme Mail'))
  fireEvent.change(screen.getByLabelText('Search apps'), { target: { value: 'mail' } })
  expect(screen.queryByText('Bolt Chat')).toBeNull()
  fireEvent.click(screen.getByText('Acme Mail'))
  expect(await screen.findByText('Read your email')).toBeTruthy()
  expect(screen.getByText('What you are allowing')).toBeTruthy()
  expect(screen.queryByText('Category copy that must NOT show')).toBeNull()
  fireEvent.click(screen.getByLabelText('Back to apps'))
  expect(await screen.findByTestId('connect-tiles')).toBeTruthy()
})

it('provider not set up: no Connect button, Ask my admin instead', async () => {
  describe.mockResolvedValue({
    app, capabilities: [], methods: [method], chosen: method,
    provider: 'microsoft', provider_ready: false,
    access: [{ sentence: 'Read your email', group: 'mail', writes: false, sensitive: false }],
  })
  render(<ConnectSheet appId="acme_mail" onClose={() => {}} />)
  const ask = await screen.findByRole('button', { name: 'Ask my admin' })
  expect(screen.queryByRole('button', { name: /Connect Acme Mail/ })).toBeNull()
  expect(screen.getByText(/Acme Mail is not set up for everyone/)).toBeTruthy()
  // opened on a known app: no back arrow
  expect(screen.queryByLabelText('Back to apps')).toBeNull()
  fireEvent.click(ask)
  await waitFor(() => expect(requestConnectAccess).toHaveBeenCalledWith('acme_mail'))
  expect(await screen.findByText(/Asked Pat Admin/)).toBeTruthy()
  expect(startConnect).not.toHaveBeenCalled()
})

it('a non-provider app keeps its capability copy and Connect button', async () => {
  describe.mockResolvedValue({ app, capabilities: ['Read things', 'Neo never deletes'], methods: [method], chosen: method })
  render(<ConnectSheet appId="acme_mail" onClose={() => {}} />)
  expect(await screen.findByText('Read things')).toBeTruthy()
  expect(screen.getByText('What Neo will be able to do')).toBeTruthy()
  expect(screen.getByRole('button', { name: /Connect Acme Mail/ })).toBeTruthy()
})

it('says which app nobody has tried with a real account, and only that one', async () => {
  render(<ConnectSheet onClose={() => {}} />)
  const rows = [...(await screen.findByTestId('connect-tiles')).querySelectorAll('li')]
  const said = (name: string) => rows.find(r => r.textContent?.includes(name))?.textContent
  expect(said('Acme Mail')).toContain('Not yet tested')
  expect(said('Bolt Chat')).not.toContain('Not yet tested')
})
