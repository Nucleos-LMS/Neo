import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { AppsPage } from './AppsPage'

/* A connection pinned from the Connections page before it is connected
 * shows in Pinned; unpinned, a not-connected app stays off Apps. */

const azure = { id: 'azure_portal', name: 'Azure Portal', status: 'ready', connected: 0, connections: [] }

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  vi.spyOn(api, 'listOrgApps').mockResolvedValue([] as never)
  vi.spyOn(api, 'getIntegrations').mockResolvedValue({ catalog: { apps: [azure] } } as never)
  vi.spyOn(api, 'getSkills').mockResolvedValue({ skills: [] } as never)
  vi.spyOn(api, 'getMe').mockResolvedValue({ email: 'a@example.com', role: 'member' } as never)
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }))
})
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

it('a pinned, not-yet-connected connection shows in Pinned', async () => {
  vi.spyOn(api, 'getSettings').mockResolvedValue({ settings: { pinned_apps: ['conn:azure_portal'] } } as never)
  render(<MemoryRouter><AppsPage /></MemoryRouter>)
  await waitFor(() => expect(screen.getByRole('heading', { name: /^Pinned/ })).toBeTruthy())
  const pinned = screen.getByRole('heading', { name: /^Pinned/ }).closest('section')!
  await waitFor(() => expect(within(pinned).getByRole('button', { name: 'Azure Portal' })).toBeTruthy())
})

it('an unpinned, not-connected connection is not on Apps', async () => {
  vi.spyOn(api, 'getSettings').mockResolvedValue({ settings: { pinned_apps: ['builtin:skills'] } } as never)
  render(<MemoryRouter><AppsPage /></MemoryRouter>)
  await waitFor(() => expect(screen.getByRole('heading', { name: /^Pinned/ })).toBeTruthy())
  expect(screen.queryByRole('button', { name: 'Azure Portal' })).toBeNull()
})
