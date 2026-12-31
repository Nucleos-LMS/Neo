/* Settings > Updates > "Let Neo change itself": the one place allow_neo_mods
 * is switched after setup. Refusals across the app send people here by name. */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const api = vi.hoisted(() => ({ getMe: vi.fn(), getNeoUpdates: vi.fn(), putNeoUpdateSettings: vi.fn() }))
vi.mock('../../lib/api', async (orig) => ({
  ...(await orig<typeof import('../../lib/api')>()), ...api,
}))

import { NeoUpdatesPane } from './NeoUpdatesPane'

const settings = {
  update_mode: 'manual', update_channel: 'stable', update_window: '02:00-05:00',
  share_usage_stats: false, allow_neo_mods: false,
}

async function renderPane(role: string) {
  api.getMe.mockResolvedValue({ role, email: 'a@example.org' })
  api.getNeoUpdates.mockResolvedValue({
    current: { version: '2026.11.20.3', source_sha: 'abc', channel: 'stable', from: 'manifest' },
    settings, status: null, pending_request: null, installed_via_neo: true,
    client: { enrolled: false }, publisher_enabled: false, os_patch: null,
    share_explainer: { summary: 's', fields: [], off: 'o' },
  })
  render(<MemoryRouter><NeoUpdatesPane /></MemoryRouter>)
  return await screen.findByRole('switch', { name: 'Let Neo change itself' }) as HTMLButtonElement
}

describe('Let Neo change itself', () => {
  beforeEach(() => { vi.clearAllMocks() })

  it('a super admin turns it on, and the switch shows the saved value', async () => {
    api.putNeoUpdateSettings.mockResolvedValue({ ok: true, settings: { ...settings, allow_neo_mods: true } })
    const sw = await renderPane('super_admin')
    expect(sw.getAttribute('aria-checked')).toBe('false')
    fireEvent.click(sw)
    await waitFor(() => expect(sw.getAttribute('aria-checked')).toBe('true'))
    expect(api.putNeoUpdateSettings).toHaveBeenCalledWith({ allow_neo_mods: true })
  })

  it('an admin who is not a super admin can only see it', async () => {
    const sw = await renderPane('admin')
    expect(sw.disabled).toBe(true)
  })

  it('stays off when saving fails', async () => {
    api.putNeoUpdateSettings.mockRejectedValue(new Error('super_admin_required'))
    const sw = await renderPane('super_admin')
    fireEvent.click(sw)
    expect(await screen.findByText(/super_admin_required/)).toBeTruthy()
    expect(sw.getAttribute('aria-checked')).toBe('false')
  })
})
