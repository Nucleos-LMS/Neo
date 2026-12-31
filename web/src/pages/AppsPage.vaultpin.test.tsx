import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { AppsPage } from './AppsPage'

/* A pinned vault entry (vault:<id>) is a tile in Pinned and
 * nowhere else; the vault list is only fetched when something is pinned. */

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  vi.spyOn(api, 'listOrgApps').mockResolvedValue([] as never)
  vi.spyOn(api, 'getIntegrations').mockResolvedValue({ catalog: { apps: [] } } as never)
  vi.spyOn(api, 'getSkills').mockResolvedValue({ skills: [] } as never)
  vi.spyOn(api, 'getMe').mockResolvedValue({ email: 'a@example.com', role: 'member' } as never)
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }))
})
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

it('a pinned vault entry shows in Pinned with its label', async () => {
  vi.spyOn(api, 'getSettings').mockResolvedValue({ settings: { pinned_apps: ['vault:7'] } } as never)
  const lv = vi.spyOn(api, 'listVault').mockResolvedValue({
    provisioned: true,
    entries: [{ id: '7', label: 'Azure sandbox MFA', kind: 'login' }, { id: '8', label: 'Other', kind: 'login' }],
  } as never)
  render(<MemoryRouter><AppsPage /></MemoryRouter>)
  // The page's first render is slow (about 1.5 s alone), so the default 1 s
  // window flaked on a busy machine. Same assertion, explicit wait.
  await waitFor(() => expect(screen.getByRole('button', { name: 'Azure sandbox MFA' })).toBeTruthy(), { timeout: 8000 })
  const pinned = screen.getByRole('heading', { name: /^Pinned/ }).closest('section')!
  expect(within(pinned).getByRole('button', { name: 'Azure sandbox MFA' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Other' })).toBeNull()
  expect(lv).toHaveBeenCalled()
})

it('no vault pin, no vault fetch', async () => {
  vi.spyOn(api, 'getSettings').mockResolvedValue({ settings: { pinned_apps: ['builtin:skills'] } } as never)
  const lv = vi.spyOn(api, 'listVault').mockResolvedValue({ provisioned: true, entries: [] } as never)
  render(<MemoryRouter><AppsPage /></MemoryRouter>)
  await waitFor(() => expect(screen.getByRole('heading', { name: /^Pinned/ })).toBeTruthy())
  expect(lv).not.toHaveBeenCalled()
})
