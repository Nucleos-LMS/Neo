import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { AppsPage } from './AppsPage'

/* Sort button (Avery: "why isn't apps properly alphabetically
 * sorted? add a sort button"). By type = sections, each A-Z. A-Z = one list
 * of everything, so a connection is not stranded in the last section. */

const catalog = [
  { id: 'zoom', name: 'Zoom', icon: 'zoom', status: 'connected', connected: 1, connections: [] },
  { id: 'slack', name: 'Slack', icon: 'slack', status: 'connected', connected: 1, connections: [] },
  { id: 'asana', name: 'Asana', icon: 'asana', status: 'connected', connected: 1, connections: [] },
]
const neo = [
  { slug: 'r_tool', display_name: 'Reports', kind: 'app', _has_ui: true },
  { slug: 'b_tool', display_name: 'Budget', kind: 'app', _has_ui: true },
  { slug: 'old', display_name: 'Old thing', kind: 'app', _has_ui: true, _archived: true },
]
let pins: string[] = []

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  pins = []
  vi.spyOn(api, 'listOrgApps').mockResolvedValue(neo as never)
  vi.spyOn(api, 'getIntegrations').mockResolvedValue({ catalog: { apps: catalog } } as never)
  vi.spyOn(api, 'getSkills').mockResolvedValue({ skills: [] } as never)
  vi.spyOn(api, 'getMe').mockResolvedValue({ email: 'a@example.com', role: 'member' } as never)
  vi.spyOn(api, 'getSettings').mockImplementation(async () => ({ settings: { pinned_apps: pins } }) as never)
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }))
})
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

const page = () => render(<MemoryRouter><AppsPage /></MemoryRouter>)
const heading = (t: RegExp) => screen.queryByRole('heading', { name: t })
const tilesIn = (el: HTMLElement) => within(el).getAllByRole('button', { name: /^(?!More options|Archived)/ })
  .map(b => b.getAttribute('aria-label'))
const byName = (xs: (string | null)[]) =>
  [...xs].sort((a, b) => a!.localeCompare(b!, undefined, { sensitivity: 'base', numeric: true }))

it('defaults to grouped sections', async () => {
  page()
  await waitFor(() => expect(heading(/^Connected apps/)).toBeTruthy())
  expect(heading(/^All apps/)).toBeNull()
  expect(screen.getByRole('button', { name: /Switch to A to Z/ })).toBeTruthy()
})

it('A-Z puts every app in one alphabetical list, pinned still on top, and remembers it', async () => {
  pins = ['conn:zoom']
  page()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Slack' })).toBeTruthy())
  await waitFor(() => expect(screen.getByRole('button', { name: 'Reports' })).toBeTruthy())
  fireEvent.click(screen.getByRole('button', { name: /Switch to A to Z/ }))
  const all = heading(/^All apps/)!.closest('section')!
  const names = tilesIn(all)
  expect(names).toEqual(byName(names))
  expect(names).toEqual(expect.arrayContaining(['Asana', 'Budget', 'Reports', 'Slack', 'Settings']))
  expect(names).not.toContain('Zoom') // pinned, so it is in Pinned
  expect(names).not.toContain('Old thing') // archived stays behind Archived
  expect(heading(/^Connected apps/)).toBeNull()
  expect(heading(/^Built in/)).toBeNull()
  expect(tilesIn(heading(/^Pinned/)!.closest('section')!)).toEqual(['Zoom'])
  expect(localStorage.getItem('neo:apps-sort:v1')).toBe('az')
})

it('a remembered A-Z choice is used on the next visit, and toggles back', async () => {
  localStorage.setItem('neo:apps-sort:v1', 'az')
  page()
  await waitFor(() => expect(heading(/^All apps/)).toBeTruthy())
  fireEvent.click(screen.getByRole('button', { name: /Switch to grouped/ }))
  await waitFor(() => expect(heading(/^Connected apps/)).toBeTruthy())
  expect(localStorage.getItem('neo:apps-sort:v1')).toBe('grouped')
})

it('Archived still opens from the A-Z view', async () => {
  localStorage.setItem('neo:apps-sort:v1', 'az')
  page()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Archived (1)' })).toBeTruthy())
  fireEvent.click(screen.getByRole('button', { name: 'Archived (1)' }))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Old thing' })).toBeTruthy())
})
