import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'

// A device share granted by card could not be seen or
// revoked anywhere in the app. Settings > Devices now lists who a device is
// shared with and revokes through POST /api/devices/{id}/revoke.

type Share = { email: string; shared_by: string; created_at: number }

let shares: Share[]
let calls: { url: string; init?: RequestInit }[]

function stubFetch() {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      calls.push({ url, init })
      if (url.endsWith('/revoke')) {
        const { email } = JSON.parse(String(init?.body || '{}'))
        shares = shares.filter(s => s.email !== email)
        return new Response(JSON.stringify({ ok: true, shares }), { status: 200 })
      }
      if (url === '/api/devices') {
        return new Response(
          JSON.stringify({
            devices: [
              { device_id: 'dev-air', label: 'Studio Air', owned: true, shares, permissions: {} },
              { device_id: 'dev-other', label: 'Their Mini', owned: false },
            ],
            permission_catalog: [],
          }),
          { status: 200 },
        )
      }
      return new Response('{}', { status: 404 })
    }),
  )
}

beforeEach(() => {
  shares = [
    { email: 'sam@example.com', shared_by: 'owner@example.com', created_at: 1765000000 },
    { email: 'jo@example.com', shared_by: 'owner@example.com', created_at: 1765100000 },
  ]
  calls = []
  vi.resetModules()
  stubFetch()
})

afterEach(() => {
  vi.unstubAllGlobals()
})

it('lists who an owned device is shared with, and a two-tap revoke removes them', async () => {
  const { DeviceShares } = await import('./DeviceShares')
  render(<DeviceShares label="Studio Air" />)

  expect(await screen.findByText('sam@example.com')).toBeTruthy()
  expect(screen.getByText('jo@example.com')).toBeTruthy()
  expect(screen.getByText('Shared with')).toBeTruthy()

  const btn = screen.getByRole('button', { name: "Revoke sam@example.com's access to Studio Air" })
  fireEvent.click(btn)
  // First tap only arms it: nothing is revoked yet.
  expect(btn.textContent).toBe('Confirm revoke')
  expect(calls.some(c => c.url.endsWith('/revoke'))).toBe(false)

  fireEvent.click(btn)
  await waitFor(() => expect(screen.queryByText('sam@example.com')).toBeNull())
  const post = calls.find(c => c.url === '/api/devices/dev-air/revoke')
  expect(post?.init?.method).toBe('POST')
  expect(JSON.parse(String(post?.init?.body))).toEqual({ email: 'sam@example.com' })
  expect(screen.getByText('jo@example.com')).toBeTruthy()
})

it('says the device is private when nobody has a share', async () => {
  shares = []
  const { DeviceShares } = await import('./DeviceShares')
  render(<DeviceShares label="Studio Air" />)
  expect(await screen.findByText(/Only you can use this device/)).toBeTruthy()
})

it('renders nothing for a device shared WITH me (not mine to revoke)', async () => {
  const { DeviceShares } = await import('./DeviceShares')
  const { container } = render(<DeviceShares label="Their Mini" />)
  await waitFor(() => expect(calls.length).toBeGreaterThan(0))
  expect(container.textContent).toBe('')
})
