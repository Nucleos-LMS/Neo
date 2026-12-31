import { afterEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

// The org admin sets a provider up once. The secret is
// write-only, and an untouched form saves nothing.

const setup = {
  id: 'microsoft', display: 'Microsoft 365', auth_kind: 'oauth2', configured: true, ready: true,
  source: 'settings', client_id: 'client-123', tenant: 'example-tenant', has_secret: true,
  redirect_uri: 'https://neo.example.test/auth/microsoft/callback', console_url: '',
  setup_steps: ['Register an app.'],
  fields: [
    { key: 'oauth_microsoft_client_id', label: 'Application (client) ID', secret: false, required: true, default: '', help: '', value: 'client-123', is_set: true },
    { key: 'secret', label: 'Client secret', secret: true, required: true, default: '', help: '', value: '', is_set: true },
  ],
  permissions: [],
}
const save = vi.fn()

vi.mock('../../lib/api', async importOriginal => ({
  ...(await importOriginal<typeof import('../../lib/api')>()),
  getMe: vi.fn(async () => ({ role: 'owner' })),
  listConnectProviders: vi.fn(async () => ({ providers: [
    { id: 'microsoft', display: 'Microsoft 365', auth_kind: 'oauth2', configured: true, ready: true, source: 'settings' },
    { id: 'slack', display: 'Slack', auth_kind: 'oauth2', configured: false, ready: false, source: 'none' },
  ] })),
  getConnectProvider: vi.fn(async () => setup),
  saveConnectProvider: (...a: unknown[]) => save(...a),
}))

import { ConnectProvidersPane, errText } from './ConnectProvidersPane'

afterEach(() => { cleanup(); save.mockReset() })

it('lists providers with plain status, secret field is empty, untouched save sends nothing', async () => {
  render(<ConnectProvidersPane />)
  expect(await screen.findByText('Not set up')).toBeTruthy()
  fireEvent.click(screen.getByText('Microsoft 365'))
  const secret = await screen.findByLabelText('Client secret') as HTMLInputElement
  expect(secret.value).toBe('')
  expect(secret.placeholder).toMatch(/Saved/)
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))
  expect(await screen.findByText('Nothing changed.')).toBeTruthy()
  expect(save).not.toHaveBeenCalled()
})

it('a typed secret is sent once and cleared from the form', async () => {
  save.mockResolvedValue(setup)
  render(<ConnectProvidersPane />)
  fireEvent.click(await screen.findByText('Microsoft 365'))
  const secret = await screen.findByLabelText('Client secret') as HTMLInputElement
  fireEvent.change(secret, { target: { value: 'fake-secret' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))
  await waitFor(() => expect(save).toHaveBeenCalledWith('microsoft', { values: {}, secret: 'fake-secret' }))
  await waitFor(() => expect((screen.getByLabelText('Client secret') as HTMLInputElement).value).toBe(''))
})

it('errors are words, keyed on status/code not message', () => {
  expect(errText({ status: 403, message: 'whatever' })).toMatch(/super admin/)
  expect(errText({ status: 400, code: 'invalid_value', message: 'x' })).toMatch(/does not look right/)
  expect(errText({ status: 500, message: 'Server trouble' })).toBe('Server trouble')
})
