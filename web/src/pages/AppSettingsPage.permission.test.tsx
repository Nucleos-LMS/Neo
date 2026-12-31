import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { PermissionRow } from './AppSettingsPage'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

test('a yes carries what was shown, and a refusal is said and reloads', async () => {
  const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(async () => new Response(
    JSON.stringify({ error: 'refused', detail: 'changed since you opened this page' }),
    { status: 400, headers: { 'Content-Type': 'application/json' } }))
  vi.stubGlobal('fetch', fetchMock)
  const reload = vi.fn()
  render(<PermissionRow slug="desk" canGrant onChanged={reload}
    text="It asks for: clickup: /list/*/task."
    row={{ permission: 'connections', granted: false, seen: 'abc' }} />)
  expect(screen.getByText(/clickup: \/list/)).toBeTruthy()
  fireEvent.click(screen.getByRole('switch'))
  await waitFor(() => expect(reload).toHaveBeenCalled())
  expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual(
    { permission: 'connections', granted: true, seen: 'abc' })
  expect(screen.getByRole('alert').textContent).toBeTruthy()
})
