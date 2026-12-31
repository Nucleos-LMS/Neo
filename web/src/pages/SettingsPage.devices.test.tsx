// @vitest-environment jsdom
import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { SettingsPage } from './SettingsPage'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

test.each([[{}, false], [{ mac_zip_arm64: 'Neo-mac-AppleSilicon.zip' }, true]])(
  'the empty device list names a download only when there is one: %j', async (available, named) => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => new Response(JSON.stringify(
      String(url).includes('available.json') ? available
        : String(url).includes('desktop/status') ? { ok: true, devices: [] } : {}), { status: 200 })))
    render(<MemoryRouter initialEntries={['/settings/devices']}><Routes>
      <Route path="/settings/:pane" element={<SettingsPage pane="devices" />} />
    </Routes></MemoryRouter>)
    const text = await screen.findByText(/No devices paired yet/)
    await waitFor(() => expect(screen.queryAllByTestId('desktop-none')).toHaveLength(named ? 0 : 1))
    await waitFor(() => expect(/Download the desktop app above/.test(text.textContent!)).toBe(named))
  })
