/* Settings > Releases: while a job is in flight both Cut beta and Publish to
 * stable stay disabled and the page says what is working (two
 * taps must not queue two publishes). */
import { describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const api = vi.hoisted(() => ({
  getNeoReleases: vi.fn(),
  getMe: vi.fn(),
  syncNeoDesktop: vi.fn(),
}))
vi.mock('../../lib/api', async (orig) => ({
  ...(await orig<typeof import('../../lib/api')>()),
  getNeoReleases: api.getNeoReleases,
  getMe: api.getMe,
  syncNeoDesktop: api.syncNeoDesktop,
  getNeoSigningKey: vi.fn(() => new Promise(() => {})),
}))

import { NeoReleasesPane } from './NeoUpdatesPane'

function payload(jobs: unknown[], desktop?: unknown) {
  return {
    ...(desktop ? { desktop } : {}),
    gates: { publisher_enabled: false, signing_key_present: true, signing_key_label: 'k', ready: true },
    channels: {
      beta: { version: '2026.11.20.3', published_at: '2026-11-20T22:02:10Z' },
      stable: { version: '2026.11.20.2', published_at: '2026-11-20T22:05:02Z' },
    },
    history: { beta: [], stable: [] }, artifacts: [], bootstrap: { present: false }, jobs,
  }
}

async function renderPane(jobs: unknown[], desktop?: unknown, role = 'super_admin') {
  api.getMe.mockResolvedValue({ role, email: 'a@example.org' })
  api.getNeoReleases.mockResolvedValue(payload(jobs, desktop))
  render(<MemoryRouter><NeoReleasesPane /></MemoryRouter>)
  await screen.findByText('Publish to stable', { selector: 'button' })
}

describe('NeoReleasesPane', () => {
  it('disables Cut beta and Publish while any job is active, and says so', async () => {
    await renderPane([{ id: 'publish-stable-20261120T220454Z-1', action: 'publish-stable',
      state: 'queued', version: '2026.11.20.3', created_at: '2026-11-20T22:04:54Z', current: true }])
    const publish = screen.getByText('Publish to stable', { selector: 'button' }) as HTMLButtonElement
    expect(publish.disabled).toBe(true)
    fireEvent.change(screen.getByPlaceholderText('commit sha'), { target: { value: 'abcdef1' } })
    const cut = screen.getByText('Cut beta', { selector: 'button' }) as HTMLButtonElement
    expect(cut.disabled).toBe(true)
    expect(screen.getByText('Publishing 2026.11.20.3 to stable…')).toBeTruthy()
    expect(screen.getByText(/Disabled while a publish is in progress/)).toBeTruthy()
  })

  it('enables them again when nothing is active', async () => {
    await renderPane([{ id: 'publish-stable-20261120T220454Z-1', action: 'publish-stable',
      state: 'done', version: '2026.11.20.2', finished_at: '2026-11-20T22:05:02Z', current: true }])
    await waitFor(() => {
      const publish = screen.getByText('Publish to stable', { selector: 'button' }) as HTMLButtonElement
      expect(publish.disabled).toBe(false)
    })
    expect(screen.getByTestId('release-health').textContent).toContain('All good')
  })

  // The publisher's own desktop download follows stable.
  const behind = { served: '0.6.6', stable: '0.8.1', stable_release: '2026.11.20.2',
    differs: true, update_available: true, last_sync: null }

  it('shows the served vs stable desktop app and warns when they differ', async () => {
    await renderPane([], behind)
    expect(screen.getByTestId('desktop-versions').textContent)
      .toBe('Desktop app on this server: 0.6.6 · in stable: 0.8.1')
    expect(screen.getByRole('alert').textContent).toMatch(/not getting the stable desktop app/)
  })

  it('no warning when the server serves what stable ships', async () => {
    await renderPane([], { ...behind, served: '0.8.1', differs: false, update_available: false })
    expect(screen.getByTestId('desktop-versions').textContent).toContain('0.8.1 · in stable: 0.8.1')
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('the super-admin button starts a desktop app update', async () => {
    api.syncNeoDesktop.mockResolvedValue({ job: 'sync-desktop-1', state: 'queued' })
    await renderPane([], behind)
    const btn = await screen.findByText('Update desktop app from stable', { selector: 'button' }) as HTMLButtonElement
    await waitFor(() => expect(btn.disabled).toBe(false))
    fireEvent.click(btn)
    await waitFor(() => expect(api.syncNeoDesktop).toHaveBeenCalledTimes(1))
  })

  it('the button is disabled while a job is active', async () => {
    await renderPane([{ id: 'sync-desktop-2', action: 'sync-desktop', state: 'running',
      created_at: '2026-11-21T10:00:00Z', current: true }], behind)
    const btn = screen.getByText('Update desktop app from stable', { selector: 'button' }) as HTMLButtonElement
    expect(btn.disabled).toBe(true)
    expect(screen.getByText(/Disabled while a desktop app update is in progress/)).toBeTruthy()
  })

  it('shows the last update outcome', async () => {
    await renderPane([], { ...behind, last_sync: { id: 'sync-desktop-3', action: 'sync-desktop',
      state: 'done', desktop_summary: 'Desktop app on this server was NOT updated: build failed.' } })
    expect(screen.getByText(/Last update: Desktop app on this server was NOT updated/)).toBeTruthy()
  })
})
