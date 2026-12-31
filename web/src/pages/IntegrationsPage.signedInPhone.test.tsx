import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { IntegrationsPage } from './IntegrationsPage'

/* At 390px the collapsed signed-in-only Google row truncated the
   address to "mem…" because "Connect Gmail" took the row's width. Below sm the
   row now wraps and the action drops to its own full-width line; at sm+ the
   layout is the old single line. */

const row = {
  slug: 'google_primary', display_name: 'Google', kind: 'oauth', status: 'expired',
  signed_in_only: true, identity: 'member@example.com',
  connect_action: { label: 'Connect Gmail', href: '/auth/google/connect/google_personal?scopes=gmail' },
  actions: [], scopes: [],
}
const google = { id: 'google', name: 'Google', status: 'expired', connected: 0, connections: [row] }

beforeEach(() => {
  vi.spyOn(api, 'getIntegrations').mockResolvedValue({
    groups: [{ title: 'x', rows: [row], connected: 0, total: 1 }],
    catalog: { apps: [google], available: [] },
    summary: { connected: 0 },
  } as never)
  vi.spyOn(api, 'listOrgApps').mockResolvedValue([] as never)
  vi.spyOn(api, 'getMe').mockResolvedValue({ email: 'member@example.com', role: 'member' } as never)
  vi.spyOn(api, 'getSettings').mockResolvedValue({ settings: {} } as never)
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }))
})
afterEach(() => { vi.restoreAllMocks() })

it('wraps Connect Gmail below the address on phones, single line on desktop', async () => {
  render(<MemoryRouter initialEntries={['/integrations?app=google']}><IntegrationsPage /></MemoryRouter>)
  const btn = await screen.findByTestId('signed-in-only-connect')
  expect(btn.textContent).toBe('Connect Gmail')
  // phone: own line after the caret; desktop: back in place, natural width
  for (const c of ['order-last', 'w-full', 'sm:order-none', 'sm:w-auto']) expect(btn.className).toContain(c)
  const rowEl = btn.parentElement as HTMLElement
  for (const c of ['flex-wrap', 'sm:flex-nowrap']) expect(rowEl.className).toContain(c)
  expect(screen.getAllByText('member@example.com').length).toBeGreaterThan(0)
})
