import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'

// The card is per VIEWER: the same CONNECT_CARD in a
// shared thread must steer a teammate with no Neo computer of their own to
// install one, and must label a device that is only shared with them.

vi.mock('../../lib/api', () => ({
  getIntegrationStatus: vi.fn(async () => ({
    connected: false,
    actions: ['connect'],
    start_route: '/browser-session/azure_portal',
  })),
  refreshIntegration: vi.fn(),
  disconnectIntegration: vi.fn(),
  setConnectionRuntime: vi.fn(async () => ({})),
}))

import { ConnectCard, DESKTOP_SETUP_HREF } from './ConnectCard'

let devices: unknown[] = []

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (String(url).includes('/api/desktop/status')) {
      return new Response(JSON.stringify({ ok: true, devices }))
    }
    return new Response('{}')
  }))
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const meta = { slug: 'azure_portal', display_name: 'Azure Portal', mode: 'reconnect' }

it('a viewer with no computer of their own is told to connect theirs, linked to the installers', async () => {
  devices = []
  render(<ConnectCard meta={meta} />)
  await waitFor(() => expect(screen.getByTestId('no-own-device')).toBeTruthy(), { timeout: 8000 })
  const link = screen.getByTestId('connect-own-device')
  expect(link.getAttribute('href')).toBe(DESKTOP_SETUP_HREF)
  expect(link.textContent).toContain('Connect your computer')
  expect(screen.getByText(/don't have a computer connected to Neo yet/)).toBeTruthy()
})

it('a viewer whose only device is SHARED with them still gets the prompt, and the device says whose it is', async () => {
  devices = [{ label: 'Owners-Mac-mini.local', owned: false, owner_email: 'owner@example.com', bridge_ready: true, online: true }]
  render(<ConnectCard meta={meta} />)
  await waitFor(() => expect(screen.getByTestId('no-own-device')).toBeTruthy(), { timeout: 8000 })
  expect(screen.getByText(/shared by owner@example\.com/)).toBeTruthy()
})

it('the owner of a device sees their devices, no setup prompt, and an Add-a-computer link', async () => {
  devices = [{ label: 'OwnersMBP', owned: true, bridge_ready: true, online: true }]
  render(<ConnectCard meta={meta} />)
  await waitFor(() => expect(screen.getByRole('option', { name: /OwnersMBP/ })).toBeTruthy(), { timeout: 8000 })
  // "Auto" never names a device: auto can fall back to Neo's
  // server, so promising a specific machine was a lie.
  const auto = screen.getAllByRole('option').find(o => (o as HTMLOptionElement).value === 'auto')
  expect(auto?.textContent?.trim()).toBe('Auto')
  expect(screen.queryByTestId('no-own-device')).toBeNull()
  expect(screen.getByTestId('connect-own-device').textContent).toContain('Add a computer')
  expect(screen.queryByText(/shared by/)).toBeNull()
})
