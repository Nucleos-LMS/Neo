import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { IntegrationsPage } from './IntegrationsPage'

/* Someone who has not connected an app must see, without opening anything,
   that they can ask for the shared sign-in. */

const row = { slug: 'tracker', display_name: 'Tracker', kind: 'api_key', status: 'disconnected', actions: ['rotate_key'] }

beforeEach(() => {
  vi.spyOn(api, 'getIntegrations').mockResolvedValue({
    groups: [{ title: 'x', rows: [], connected: 0, total: 1 }],
    catalog: { apps: [{ id: 'tracker', name: 'Tracker', status: 'ready', connected: 0, connections: [row] }], available: [] },
    sharing: { tracker: 'approve' },
    sharing_access: { tracker: { can_change: false, state: 'ask', owner: 'alex@example.com' } },
    summary: { connected: 0 },
  } as never)
  vi.spyOn(api, 'listOrgApps').mockResolvedValue([] as never)
  vi.spyOn(api, 'getMe').mockResolvedValue({ email: 'b@example.com', role: 'member' } as never)
  vi.spyOn(api, 'getSettings').mockResolvedValue({ settings: {} } as never)
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }))
})
afterEach(() => { vi.restoreAllMocks() })

it("shows the ask on the app's own page, and it can be folded away", async () => {
  render(<MemoryRouter initialEntries={['/integrations?app=tracker']}><IntegrationsPage /></MemoryRouter>)
  expect(await screen.findByRole('button', { name: 'Ask to use it' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Collapse' }))
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Ask to use it' })).toBeNull())
})
