import { afterEach, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { OpenAppSheet, launch, openUrlFor, platformFor, rememberedTarget } from './OpenAppSheet'
import { AppLogo } from './AppLogo'
import type { CatalogApp } from '../lib/api'

const app = (rows: Record<string, unknown>[], extra: Partial<CatalogApp> = {}) => ({
  id: 'sample', name: 'Sample', description: '', icon: 'sample', multi_account: true,
  connected: 1, connections: rows, ...extra,
}) as unknown as CatalogApp

afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

it('prefers the connected row that can open a browser', () => {
  const a = app([
    { slug: 'sample_app', status: 'disconnected', open_url: 'https://other.example', browser_platform: 'other' },
    { slug: 'sample_browser', status: 'connected', open_url: 'https://app.example.com/login', browser_platform: 'sample' },
  ])
  expect(platformFor(a)).toBe('sample')
  expect(openUrlFor(a)).toBe('https://app.example.com/login')
})

it('never opens a non-https url on this device', async () => {
  const a = app([{ slug: 'x', status: 'connected', open_url: 'javascript:alert(1)' }])
  expect(openUrlFor(a)).toBeNull()
  const open = vi.spyOn(window, 'open').mockReturnValue(null)
  expect(await launch(a, { kind: 'device' })).toMatch(/no web address/)
  expect(open).not.toHaveBeenCalled()
})

it('API-only apps refuse "On Neo" without calling the server', async () => {
  const a = app([{ slug: 'clickup', status: 'connected', open_url: 'https://app.clickup.com' }])
  const f = vi.spyOn(globalThis, 'fetch')
  expect(await launch(a, { kind: 'neo' })).toMatch(/through its API/)
  expect(f).not.toHaveBeenCalled()
})

it('On a device posts that runtime and reports an offline device', async () => {
  const a = app([{ slug: 'sample_browser', status: 'connected', browser_platform: 'sample' }])
  const w = { close: vi.fn(), location: { href: '' } }
  vi.spyOn(window, 'open').mockReturnValue(w as unknown as Window)
  const f = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
    new Response(JSON.stringify({ ok: false, error: 'device_offline', label: 'Mac' }), { status: 409 }))
  expect(await launch(a, { kind: 'runtime', label: 'Mac' })).toMatch(/Mac isn't reachable/)
  expect(JSON.parse(String((f.mock.calls[0][1] as RequestInit).body))).toEqual({ runtime: 'Mac' })
  expect(w.close).toHaveBeenCalled()
})

it('lists devices, greys out the unreachable one, and disables Neo for API apps', async () => {
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({
    ok: true, devices: [{ label: 'MacBook', bridge_ready: true }, { label: 'iMac', bridge_ready: false, seconds_ago: 7200 }],
  })))
  render(<OpenAppSheet app={app([{ slug: 'sample_browser', status: 'connected', browser_platform: 'sample', open_url: 'https://app.example.com/login' }])} onClose={() => {}} onDetails={() => {}} />)
  await waitFor(() => expect(screen.getByText('On MacBook')).toBeTruthy())
  expect(screen.getByText('On iMac').closest('button')!.disabled).toBe(true)
  expect(screen.getByText('On MacBook').closest('button')!.disabled).toBe(false)
  expect(screen.getByText('This device').closest('button')!.disabled).toBe(false)
})

it('a garbage remembered choice is ignored', () => {
  localStorage.setItem('neo.apps.openTarget.v1.sample', '{"kind":"runtime"}')
  expect(rememberedTarget('sample')).toBeNull()
})

it('a bundled brand svg beats the pipeline logo (Microsoft wordmark bug)', () => {
  const { container } = render(<AppLogo slug="microsoft" name="Microsoft 365" iconUrl="/api/logo/microsoft.com" />)
  expect(container.querySelector('img')!.getAttribute('src')).toMatch(/logos\/microsoft\.svg$/)
  const { container: c2 } = render(<AppLogo slug="cursor_billing" name="Cursor" iconUrl="/api/logo/cursor.com" />)
  expect(c2.querySelector('img')!.getAttribute('src')).toBe('/api/logo/cursor.com')
})
