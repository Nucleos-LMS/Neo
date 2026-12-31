import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { AppsPage } from './AppsPage'

/* A-Z inside every section (Avery: "let's organize apps
 * alphabetically"). Pinned keeps the order the person pinned in. */

const catalog = [
  { id: 'zoom', name: 'Zoom', icon: 'zoom', status: 'connected', connected: 1, connections: [] },
  { id: 'slack', name: 'slack', icon: 'slack', status: 'connected', connected: 1, connections: [] },
  { id: 'asana', name: 'Asana', icon: 'asana', status: 'connected', connected: 1, connections: [] },
  { id: 'hubspot', name: 'HubSpot', icon: 'hubspot', status: 'connected', connected: 1, connections: [] },
]
const neo = [
  { slug: 'z_tool', display_name: 'Zephyr Notes', kind: 'app', _has_ui: true },
  { slug: 'app10', display_name: 'App 10', kind: 'app', _has_ui: true },
  { slug: 'sample_app', display_name: 'Product13', kind: 'app', _has_ui: true },
  { slug: 'app2', display_name: 'App 2', kind: 'app', _has_ui: true },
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
const section = (title: RegExp) => screen.getByRole('heading', { name: title }).closest('section')!
const tilesIn = (el: HTMLElement) => within(el).getAllByRole('button', { name: /^(?!More options)/ })
  .map(b => b.getAttribute('aria-label'))
const sorted = (xs: (string | null)[]) =>
  [...xs].sort((a, b) => a!.localeCompare(b!, undefined, { sensitivity: 'base', numeric: true }))

it('every section lists its apps A-Z, ignoring case, numbers in number order', async () => {
  page()
  await waitFor(() => expect(tilesIn(section(/^Connected apps/))).toEqual(['Asana', 'HubSpot', 'slack', 'Zoom']))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Product13' })).toBeTruthy())
  const neoNames = ['App 2', 'App 10', 'Product13', 'Zephyr Notes']
  const all = screen.getAllByRole('button', { name: /^(?!More options)/ }).map(b => b.getAttribute('aria-label'))
  expect(all.filter(n => neoNames.includes(n!))).toEqual(neoNames)
  const built = tilesIn(section(/^Built in/))
  expect(built).toEqual(sorted(built))
})

it('Pinned keeps pin order, not A-Z', async () => {
  pins = ['conn:zoom', 'conn:asana']
  page()
  await waitFor(() => expect(tilesIn(section(/^Pinned/))).toEqual(['Zoom', 'Asana']))
})
