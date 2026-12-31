import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import * as api from '../lib/api'
import { TabsProvider, useTabs } from '../lib/tabs'
import { AppsPage } from './AppsPage'

/* Avery: "I was trying to open ... the build app on the apps page"
 * in a new tab. A tile's long-press / right-click menu offers it. */

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  sessionStorage.clear()
  vi.spyOn(api, 'listOrgApps').mockResolvedValue([] as never)
  vi.spyOn(api, 'getIntegrations').mockResolvedValue({ catalog: { apps: [] } } as never)
  vi.spyOn(api, 'getSkills').mockResolvedValue({ skills: [] } as never)
  vi.spyOn(api, 'getMe').mockResolvedValue({ email: 'a@example.com', role: 'member' } as never)
  vi.spyOn(api, 'getSettings').mockResolvedValue({ settings: {} } as never)
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }))
})
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

function Probe() {
  const { tabs } = useTabs()
  return <p data-testid="probe">{tabs.length}|{useLocation().pathname}</p>
}

it('the Build tile menu opens Build in a new Neo tab', async () => {
  render(
    <MemoryRouter initialEntries={['/apps']}>
      <TabsProvider>
        <Routes><Route path="*" element={<><Probe /><AppsPage /></>} /></Routes>
      </TabsProvider>
    </MemoryRouter>,
  )
  await waitFor(() => expect(screen.getByRole('button', { name: 'Build' })).toBeTruthy())
  fireEvent.contextMenu(screen.getByRole('button', { name: 'Build' }))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Open in new tab' }))
  expect(screen.getByTestId('probe').textContent).toBe('2|/settings/build')
})

it('without a tab system (embedded) the item is simply absent', async () => {
  render(<MemoryRouter><AppsPage /></MemoryRouter>)
  await waitFor(() => expect(screen.getByRole('button', { name: 'Build' })).toBeTruthy())
  fireEvent.contextMenu(screen.getByRole('button', { name: 'Build' }))
  expect(screen.queryByRole('menuitem', { name: 'Open in new tab' })).toBeNull()
})
