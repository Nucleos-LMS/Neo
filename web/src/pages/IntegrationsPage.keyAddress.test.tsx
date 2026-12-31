import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { IntegrationsPage } from './IntegrationsPage'

/* A key for an app a task set up is held back until its owner approved it. */

const row = { slug: 'acme', display_name: 'Acme', kind: 'api_key', status: 'not_connected', actions: ['rotate_key'] }

beforeEach(() => {
  vi.spyOn(api, 'getIntegrations').mockResolvedValue({
    groups: [{ title: 'x', rows: [row], connected: 0, total: 1 }], summary: { connected: 0 },
  } as never)
  vi.spyOn(api, 'listOrgApps').mockResolvedValue([] as never)
  vi.spyOn(api, 'getMe').mockResolvedValue({ email: 'a@example.com', role: 'member' } as never)
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }))
})
afterEach(() => { vi.restoreAllMocks() })

it('says why a key was held back, and has no button that sends it anyway', async () => {
  const send = vi.spyOn(api, 'rotateApiKey')
    .mockRejectedValue(new api.ApiError(400, 'nobody has approved the change yet', {}, 'x'))
  render(<MemoryRouter initialEntries={['/integrations']}><IntegrationsPage /></MemoryRouter>)
  fireEvent.click((await screen.findAllByRole('button', { name: /key/i }))[0])
  fireEvent.change(await screen.findByPlaceholderText('Paste the API key'), { target: { value: 'k' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save key' }))
  await screen.findByText(/nobody has approved/)
  expect(send).toHaveBeenCalledTimes(1)
  expect(screen.queryByRole('button', { name: /send the key/i })).toBeNull()
})
