import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { AppsPage } from './AppsPage'
import { clearPaintCache, notePaintUser } from '../lib/paintCache'

/* A failed load keeps the last view (Avery: "I still see zero
 * external apps" after a load hit Neo mid-restart and cached an empty grid). */

const catalog = [
  { id: 'readai', name: 'Read.AI', icon: 'readai', status: 'connected', connected: 1, connections: [] },
]
const neo = [{ slug: 'device_lab', display_name: 'Device Lab', kind: 'app', _has_ui: true }]

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  notePaintUser('a@example.com')
  vi.spyOn(api, 'listOrgApps').mockResolvedValue(neo as never)
  vi.spyOn(api, 'getIntegrations').mockResolvedValue({ catalog: { apps: catalog } } as never)
  vi.spyOn(api, 'getSkills').mockResolvedValue({ skills: [] } as never)
  vi.spyOn(api, 'getMe').mockResolvedValue({ email: 'a@example.com', role: 'member' } as never)
  vi.spyOn(api, 'getSettings').mockResolvedValue({ settings: { pinned_apps: [] } } as never)
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }))
})
afterEach(() => { vi.restoreAllMocks(); clearPaintCache(); localStorage.clear() })

const page = () => render(<MemoryRouter><AppsPage /></MemoryRouter>)

it('a failed reload keeps the apps from the last good load', async () => {
  const first = page()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Read.AI' })).toBeTruthy())
  expect(screen.getByRole('button', { name: 'Device Lab' })).toBeTruthy()
  first.unmount()

  vi.mocked(api.listOrgApps).mockRejectedValue(new Error('org apps 502'))
  vi.mocked(api.getIntegrations).mockRejectedValue(new Error('502'))
  page()
  await waitFor(() => expect(vi.mocked(api.getIntegrations).mock.calls.length).toBe(2))
  await new Promise(r => setTimeout(r, 20))
  expect(screen.getByRole('button', { name: 'Read.AI' })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Device Lab' })).toBeTruthy()
})

it('a catalog payload with no apps array is a failed load, not an empty org', async () => {
  const first = page()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Read.AI' })).toBeTruthy())
  first.unmount()
  vi.mocked(api.getIntegrations).mockResolvedValue({} as never)
  page()
  await waitFor(() => expect(vi.mocked(api.getIntegrations).mock.calls.length).toBe(2))
  await new Promise(r => setTimeout(r, 20))
  expect(screen.getByRole('button', { name: 'Read.AI' })).toBeTruthy()
})

it('with nothing cached, a failed load shows the empty state rather than spinning', async () => {
  vi.mocked(api.listOrgApps).mockRejectedValue(new Error('org apps 502'))
  vi.mocked(api.getIntegrations).mockRejectedValue(new Error('502'))
  page()
  await waitFor(() => expect(screen.getByText(/Nothing connected yet/)).toBeTruthy())
})
