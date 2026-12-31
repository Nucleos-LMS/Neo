import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { AppsPage } from './AppsPage'

/* Pinned apps: the top section of Apps, in pin order, and the Pin/Unpin
 * item in every tile's menu. */

const catalog = [
  { id: 'readai', name: 'Read.AI', icon: 'readai', status: 'connected', connected: 1, connections: [] },
  { id: 'slack', name: 'Slack', icon: 'slack', status: 'connected', connected: 1, connections: [] },
]

let saved: string[] = []

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  saved = ['conn:slack', 'builtin:skills']
  vi.spyOn(api, 'listOrgApps').mockResolvedValue([] as never)
  vi.spyOn(api, 'getIntegrations').mockResolvedValue({ catalog: { apps: catalog } } as never)
  vi.spyOn(api, 'getSkills').mockResolvedValue({ skills: [] } as never)
  vi.spyOn(api, 'getMe').mockResolvedValue({ email: 'a@example.com', role: 'member' } as never)
  vi.spyOn(api, 'getSettings').mockImplementation(async () => ({ settings: { pinned_apps: saved } }) as never)
  vi.spyOn(api, 'updateSettings').mockImplementation(async patch => {
    saved = (patch as { pinned_apps: string[] }).pinned_apps
    return { ok: true, settings: { pinned_apps: saved } } as never
  })
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }))
})
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

const page = () => render(<MemoryRouter><AppsPage /></MemoryRouter>)
const section = (title: RegExp) => screen.getByRole('heading', { name: title }).closest('section')!
const tilesIn = (el: HTMLElement) => within(el).getAllByRole('button', { name: /^(?!More options)/ })
  .map(b => b.getAttribute('aria-label'))

it('pinned apps are the first section, in pin order, and leave their own section', async () => {
  page()
  await waitFor(() => expect(screen.getByRole('heading', { name: /^Pinned/ })).toBeTruthy())
  const headings = screen.getAllByRole('heading', { level: 2 }).map(h => h.textContent)
  expect(headings[0]).toMatch(/^Pinned/)
  expect(tilesIn(section(/^Pinned/))).toEqual(['Slack', 'Skills'])
  await waitFor(() => expect(tilesIn(section(/^Connected apps/))).toEqual(['Read.AI']))
  expect(tilesIn(section(/^Built in/))).not.toContain('Skills')
})

it('the menu pins and unpins, and saves the order to settings', async () => {
  page()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Read.AI' })).toBeTruthy())
  fireEvent.contextMenu(screen.getByRole('button', { name: 'Read.AI' }))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Pin to top' }))
  await waitFor(() => expect(saved).toEqual(['conn:slack', 'builtin:skills', 'conn:readai']))
  expect(tilesIn(section(/^Pinned/))).toEqual(['Slack', 'Skills', 'Read.AI'])

  fireEvent.contextMenu(screen.getByRole('button', { name: 'Slack' }))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Unpin' }))
  await waitFor(() => expect(saved).toEqual(['builtin:skills', 'conn:readai']))
})

it('the hover "..." button opens the same menu', async () => {
  page()
  await waitFor(() => expect(screen.getByRole('button', { name: 'More options for Read.AI' })).toBeTruthy())
  fireEvent.click(screen.getByRole('button', { name: 'More options for Read.AI' }))
  const menu = screen.getByRole('menu', { name: 'Read.AI' })
  expect(within(menu).getByRole('menuitem', { name: 'Pin to top' })).toBeTruthy()
  expect(within(menu).getByRole('menuitem', { name: 'Open…' })).toBeTruthy()
})

it('a failed save puts the pins back', async () => {
  vi.mocked(api.updateSettings).mockRejectedValueOnce(new Error('offline'))
  page()
  await waitFor(() => expect(screen.getByRole('heading', { name: /^Pinned/ })).toBeTruthy())
  fireEvent.contextMenu(screen.getByRole('button', { name: 'Slack' }))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Unpin' }))
  await waitFor(() => expect(tilesIn(section(/^Pinned/))).toEqual(['Slack', 'Skills']))
})
