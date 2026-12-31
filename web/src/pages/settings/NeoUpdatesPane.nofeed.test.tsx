/* Settings > Updates without an update feed, and after a release that was undone. */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const api = vi.hoisted(() => ({ getMe: vi.fn(), getNeoUpdates: vi.fn() }))
vi.mock('../../lib/api', async (orig) => ({
  ...(await orig<typeof import('../../lib/api')>()), ...api,
}))

import { NeoUpdatesPane } from './NeoUpdatesPane'

async function renderPane(over: object) {
  api.getMe.mockResolvedValue({ role: 'super_admin', email: 'a@example.org' })
  api.getNeoUpdates.mockResolvedValue({
    current: { version: '2026.11.20.3', source_sha: 'abc', channel: 'stable', from: 'manifest' },
    settings: {
      update_mode: 'manual', update_channel: 'stable', update_window: '02:00-05:00',
      share_usage_stats: false, allow_neo_mods: false,
    },
    status: null, pending_request: null, installed_via_neo: true,
    client: { enrolled: false }, publisher_enabled: false, os_patch: null,
    share_explainer: { summary: 's', fields: [], off: 'o' }, ...over,
  })
  render(<MemoryRouter><NeoUpdatesPane /></MemoryRouter>)
  const button = async (name: string) => await screen.findByRole('button', { name }) as HTMLButtonElement
  return { check: await button('Check now'), install: await button('Install update') }
}

describe('Updates', () => {
  beforeEach(() => { vi.clearAllMocks() })

  it('with no feed both buttons are off and the page says what is missing', async () => {
    const b = await renderPane({ has_feed: false })
    expect(b.check.disabled).toBe(true)
    expect(b.install.disabled).toBe(true)
    expect(screen.getByText(/No update feed is set up on this server/)).toBeTruthy()
    expect(document.body.textContent).not.toMatch(/invite/i)
  })

  it('an open feed needs no invite: both buttons work', async () => {
    const b = await renderPane({ has_feed: true })
    expect(b.check.disabled).toBe(false)
    expect(b.install.disabled).toBe(false)
    expect(screen.queryByText(/No update feed is set up/)).toBeNull()
  })

  it('a release that did not start: plain words first, the technical text folded away', async () => {
    await renderPane({
      has_feed: true,
      status: { state: 'idle', progress: {
        active: false, result: 'rolled_back', ok: false, to_version: '2026.11.21.1',
        rolled_back_to: '2026.11.20.3', failed_step: 'health', failed_label: 'Health check',
        reason: 'neo-web failed: Connection refused', finished_at: '2026-11-21T10:00:00Z',
      } },
    })
    expect(screen.getByText(/did not start properly, so Neo went back to 2026\.11\.20\.3/)).toBeTruthy()
    expect(screen.getByText(/Connection refused/).closest('details')?.open).toBe(false)
  })
})
