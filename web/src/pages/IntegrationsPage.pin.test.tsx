import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { IntegrationsPage } from './IntegrationsPage'

/* "Pin to Apps" on a connection card writes the conn:<id> pin. */

const azure = { id: 'azure_portal', name: 'Azure Portal', status: 'connected', connected: 1, connections: [] }

beforeEach(() => {
  vi.spyOn(api, 'getIntegrations').mockResolvedValue({
    groups: [{ title: 'x', rows: [], connected: 1, total: 1 }],
    catalog: { apps: [azure], available: [] },
    summary: { connected: 1 },
  } as never)
  vi.spyOn(api, 'listOrgApps').mockResolvedValue([] as never)
  vi.spyOn(api, 'getMe').mockResolvedValue({ email: 'a@example.com', role: 'member' } as never)
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }))
})
afterEach(() => { vi.restoreAllMocks() })

it('pins and unpins a connection from its details card', async () => {
  vi.spyOn(api, 'getSettings').mockResolvedValue({ settings: { pinned_apps: ['builtin:skills'] } } as never)
  const upd = vi.spyOn(api, 'updateSettings').mockImplementation(async p =>
    ({ ok: true, settings: { pinned_apps: p.pinned_apps } }) as never)
  render(<MemoryRouter initialEntries={['/integrations?app=azure_portal']}><IntegrationsPage /></MemoryRouter>)
  const pin = await screen.findByRole('button', { name: /Pin to Apps/ })
  fireEvent.click(pin)
  expect(upd).toHaveBeenLastCalledWith({ pinned_apps: ['builtin:skills', 'conn:azure_portal'] })
  const unpin = await screen.findByRole('button', { name: /Unpin from Apps/ })
  fireEvent.click(unpin)
  await waitFor(() => expect(upd).toHaveBeenLastCalledWith({ pinned_apps: ['builtin:skills'] }))
})
