import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

// Slack removed, added back, set up for everyone and given a new key, from
// the Connect window alone; and what somebody without that right sees.

const oauth = { type: 'oauth', slug: 'slack', label: 'Sign in with Slack', detail: '', status: 'available', rank: 1 }
const org = {
  slug: 'slack', state: 'ready', missing: [] as string[], can_manage: true, can_set_up: ['Sam Admin'],
}
const base = {
  app: { id: 'slack', name: 'Slack', description: '', icon: 'slack', multi_account: false },
  capabilities: [], provider: 'slack',
}
const ready = { ...base, methods: [oauth], chosen: oauth, provider_ready: true, org_setup: org }
const needs = {
  ...base, methods: [], chosen: null, provider_ready: false,
  org_setup: { ...org, state: 'needs_setup', missing: ['Bot token'] },
}
const removed = { ...base, methods: [], chosen: null, provider_ready: false, org_setup: { ...org, state: 'removed' } }
const row = {
  slug: 'slack', display_name: 'Slack', kind: 'oauth', has_recipe: true, configured: false, ready: false,
  recipe: {
    steps: ['Open Slack'], credential_file: 'slack_oauth_client.json', credential_keys: ['client_id'], manifest: false,
    fields: [
      { key: 'bot_token', label: 'Bot token', help: 'Starts with xoxb-', secret: true, is_set: false },
      { key: 'client_id', label: 'Client ID', help: '', secret: false, is_set: true },
    ],
  },
}

const api = vi.hoisted(() => ({
  describeConnect: vi.fn(), getDesktopStatus: vi.fn(async () => ({ devices: [] })),
  startConnect: vi.fn(), advanceConnect: vi.fn(), pollConnect: vi.fn(), verifyConnect: vi.fn(),
  cancelConnect: vi.fn(), fallbackConnect: vi.fn(), requestConnectAccess: vi.fn(), rotateApiKey: vi.fn(),
  getSetupStatus: vi.fn(), getSetupManifest: vi.fn(), saveSetupCredentials: vi.fn(), restoreShippedApp: vi.fn(),
}))
vi.mock('../lib/api', () => api)

import { ConnectWizard } from './ConnectWizard'

beforeEach(() => {
  vi.clearAllMocks()
  api.getSetupStatus.mockResolvedValue({ origin: 'https://neo.example.com', rows: [row] })
  api.restoreShippedApp.mockResolvedValue({ ok: true, state: 'created' })
})
afterEach(cleanup)

const open = (d: object, props = {}) => {
  api.describeConnect.mockResolvedValue(d)
  render(<ConnectWizard appId="slack" onClose={() => {}} {...props} />)
}

it('adds a removed app back, sets it up, then offers the personal Connect', async () => {
  const onConnected = vi.fn()
  open(removed, { onConnected })
  const add = await screen.findByRole('button', { name: 'Add Slack back' })
  expect(screen.queryByText('No way in yet')).toBeNull()
  api.describeConnect.mockResolvedValue(needs)
  fireEvent.click(add)
  await screen.findByText('Set up Slack for everyone')
  expect(api.restoreShippedApp).toHaveBeenCalledWith('slack')
  expect(onConnected).toHaveBeenCalled()

  const key = await screen.findByLabelText(/^Bot token/)
  expect((key as HTMLInputElement).type).toBe('password')
  const save = screen.getByRole('button', { name: 'Check and save' }) as HTMLButtonElement
  expect(save.disabled).toBe(true)
  fireEvent.change(key, { target: { value: 'xoxb-1' } })
  api.saveSetupCredentials.mockResolvedValue({
    ok: true, workspace: 'Acme', bot: 'neo', ready: true, notes: [], next: 'The bot takes the new key within a minute.',
  })
  api.describeConnect.mockResolvedValue(ready)
  fireEvent.click(save)
  await screen.findByText('Slack is set up for everyone')
  screen.getByText('Workspace Acme, bot neo')
  screen.getByText('The bot takes the new key within a minute.')
  await screen.findByRole('button', { name: 'Connect your own Slack' })
})

it('shows why a key was refused and keeps what was typed', async () => {
  open(needs)
  const key = await screen.findByLabelText(/^Bot token/) as HTMLInputElement
  fireEvent.change(key, { target: { value: 'xoxb-bad' } })
  api.saveSetupCredentials.mockResolvedValue({ ok: false, errors: ['Slack does not know this key.'] })
  fireEvent.click(screen.getByRole('button', { name: 'Check and save' }))
  expect((await screen.findByRole('alert')).textContent).toBe('Slack does not know this key.')
  expect(key.value).toBe('xoxb-bad')
})

it('asks before moving everyone to another workspace', async () => {
  open(ready, { orgSetup: true })
  await screen.findByText('Replace the Slack key')
  fireEvent.change(await screen.findByLabelText(/^Bot token/), { target: { value: 'xoxb-2' } })
  api.saveSetupCredentials.mockResolvedValue({
    ok: false, errors: ['This key is for Other Co.'], other_workspace: { from: 'Acme', to: 'Other Co' },
  })
  fireEvent.click(screen.getByRole('button', { name: 'Check and save' }))
  const move = await screen.findByRole('button', { name: 'Switch to Other Co for everyone' })
  expect(api.saveSetupCredentials).toHaveBeenLastCalledWith('slack', { bot_token: 'xoxb-2' }, false)
  fireEvent.click(move)
  await waitFor(() => expect(api.saveSetupCredentials).toHaveBeenLastCalledWith('slack', { bot_token: 'xoxb-2' }, true))
})

it('lets an admin replace the key from a working app', async () => {
  open(ready)
  fireEvent.click(await screen.findByRole('button', { name: 'Replace key for everyone' }))
  await screen.findByText('Replace the Slack key')
})

for (const [state, d] of [['removed', removed], ['not set up', needs]] as const) {
  it(`tells a member who can help when Slack is ${state}`, async () => {
    open({ ...d, org_setup: { ...d.org_setup, can_manage: false } }, { orgSetup: true })
    await screen.findByText(/Sam Admin can do that\./)
    expect(document.querySelector('input')).toBeNull()
    api.requestConnectAccess.mockResolvedValue({ ok: true, approvers: [] })
    fireEvent.click(screen.getByRole('button', { name: 'Ask my admin' }))
    await screen.findByText('Neo could not tell anyone just now. Ask Sam Admin yourself.')
    expect(api.getSetupStatus).not.toHaveBeenCalled()
  })
}

it('gives a member one Connect button while the bot key is still missing', async () => {
  open({ ...ready, org_setup: { ...org, state: 'needs_setup', missing: ['Bot token'], can_manage: false } })
  await screen.findByRole('button', { name: 'Connect Slack' })
  expect(screen.queryByText(/for everyone/)).toBeNull()
})

it('never says keys are missing right after they were all saved', async () => {
  open(needs)
  fireEvent.change(await screen.findByLabelText(/^Bot token/), { target: { value: 'xoxb-1' } })
  api.saveSetupCredentials.mockResolvedValue({ ok: true, ready: true, missing: [], notes: [] })
  api.describeConnect.mockReturnValue(new Promise(() => {}))
  fireEvent.click(screen.getByRole('button', { name: 'Check and save' }))
  await screen.findByText('Slack is set up for everyone')
  expect(screen.queryByText(/Still missing/)).toBeNull()
})

it('says what is still missing after part of the keys were saved', async () => {
  open(needs)
  fireEvent.change(await screen.findByLabelText(/^Bot token/), { target: { value: 'xoxb-1' } })
  api.saveSetupCredentials.mockResolvedValue({ ok: true, ready: false, missing: ['App-Level Token'], notes: [] })
  fireEvent.click(screen.getByRole('button', { name: 'Check and save' }))
  await screen.findByText('Still missing: App-Level Token.')
})

it('leads to Settings for an app whose sign-in is set up there', async () => {
  api.describeConnect.mockResolvedValue({ ...needs, org_setup: { ...needs.org_setup, settings: '/settings/sign-in-apps' } })
  render(<MemoryRouter><ConnectWizard appId="slack" onClose={() => {}} orgSetup /></MemoryRouter>)
  const link = await screen.findByRole('link', { name: /Sign-in apps in Settings/ })
  expect(link.getAttribute('href')).toBe('/settings/sign-in-apps')
  expect(document.querySelector('input')).toBeNull()
})
