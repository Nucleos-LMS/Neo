import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { IntegrationsPage } from '../pages/IntegrationsPage'

/* The real page over a fake server, so what is tested is what a person sees:
   the control only for somebody who may change it, a refusal shown and the old
   choice kept, and "Ask me first" as something a member can actually do. */

const row = {
  slug: 'tool', display_name: 'Tool', kind: 'api_key', status: 'connected',
  identity: null, connect_action: null, actions: [], scopes: [], note: '',
}
let access: Record<string, unknown>
// What the server has stored; like the real one it keeps a choice it accepted.
let stored: string
let borrow: Record<string, unknown[]>
let calls: { url: string; method: string; body: unknown }[]
let answer: (url: string, method: string) => Response | null

const json = (b: unknown, status = 200) => new Response(JSON.stringify(b), {
  status, headers: { 'content-type': 'application/json' },
})

beforeEach(() => {
  access = {}
  stored = 'approve'
  borrow = { incoming: [], outgoing: [], granted: [] }
  calls = []
  answer = () => null
  vi.stubGlobal('fetch', vi.fn(async (u: RequestInfo | URL, init?: RequestInit) => {
    const url = String(u)
    const method = init?.method ?? 'GET'
    if (method !== 'GET') calls.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : null })
    const custom = answer(url, method)
    if (custom) {
      if (custom.ok && method === 'PATCH' && url.includes('/sharing')) stored = JSON.parse(String(init?.body)).policy
      return custom
    }
    if (url.includes('/connections/borrow-requests')) return json(borrow)
    if (url.endsWith('/api/integrations')) {
      return json({
        rows: [row], groups: [{ title: 'x', rows: [row], connected: 1, total: 1 }],
        summary: { connected: 1 }, sharing: { tool: stored }, sharing_access: access,
        catalog: { apps: [{ id: 'tool', name: 'Tool', status: 'connected', connected: 1, connections: [row] }], available: [] },
      })
    }
    if (url.includes('/api/org/apps')) return json({ apps: [] })
    if (url.endsWith('/api/me')) return json({ email: 'me@example.com', role: 'member' })
    return json({})
  }))
})
afterEach(() => { vi.unstubAllGlobals() })

const open = async () => {
  render(<MemoryRouter initialEntries={['/integrations?app=tool']}><IntegrationsPage /></MemoryRouter>)
  // The row is already open when there is something to say about sharing.
  const toggle = await screen.findByRole('button', { name: /^(Expand|Collapse)$/ })
  if (toggle.getAttribute('aria-label') === 'Expand') fireEvent.click(toggle)
}

it('does not show the control to somebody who cannot change it', async () => {
  access = { tool: { can_change: false, state: 'open', owner: 'alex@example.com' } }
  await open()
  expect(await screen.findByText(/whole team can use the shared Tool sign-in/)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Only me' })).toBeNull()
})

it('shows nothing about sharing when the server says nothing about it', async () => {
  await open()
  expect(screen.queryByRole('button', { name: 'Only me' })).toBeNull()
  expect(screen.queryByTestId('shared-sign-in')).toBeNull()
})

it('shows a refusal and keeps the old choice', async () => {
  access = { tool: { can_change: true } }
  answer = (u, m) => m === 'PATCH' && u.includes('/sharing')
    ? json({ ok: false, error: 'not_authorized', detail: "Only this connection's owner can change this." }, 403) : null
  await open()
  fireEvent.click(await screen.findByRole('button', { name: 'Anyone in my org' }))
  expect((await screen.findByRole('alert')).textContent).toContain("Only this connection's owner")
  expect(screen.getByRole('button', { name: 'Ask me first' }).getAttribute('aria-pressed')).toBe('true')
  expect(screen.getByRole('button', { name: 'Anyone in my org' }).getAttribute('aria-pressed')).toBe('false')
})

it('lets a member ask, with a reason, and says it is waiting', async () => {
  access = { tool: { can_change: false, state: 'ask', owner: 'alex@example.com' } }
  answer = (u, m) => {
    if (m !== 'POST' || !u.includes('request-borrow')) return null
    access = { tool: { can_change: false, state: 'asked', owner: 'alex@example.com' } }
    return json({ request: { id: 'ar_1', status: 'pending' } }, 201)
  }
  await open()
  fireEvent.click(await screen.findByRole('button', { name: 'Ask to use it' }))
  fireEvent.change(screen.getByLabelText('What do you need it for?'), { target: { value: 'weekly report' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send request' }))
  expect(await screen.findByText(/Waiting for alex@example.com/)).toBeTruthy()
  expect(calls).toEqual([{ url: expect.stringContaining('/connections/tool/request-borrow'), method: 'POST', body: { reason: 'weekly report' } }])
})

it('does not claim it was sent when the server refused the request', async () => {
  access = { tool: { can_change: false, state: 'ask', owner: 'alex@example.com' } }
  answer = (_u, m) => m === 'POST' ? json({ detail: 'Not possible right now.' }, 409) : null
  await open()
  fireEvent.click(await screen.findByRole('button', { name: 'Ask to use it' }))
  fireEvent.click(screen.getByRole('button', { name: 'Send request' }))
  expect((await screen.findByRole('alert')).textContent).toContain('Not possible right now.')
  expect(screen.queryByText(/Waiting for/)).toBeNull()
})

it('lets the owner answer a request and take a yes back', async () => {
  access = { tool: { can_change: true } }
  borrow = {
    incoming: [{ id: 'ar_9', requester_email: 'kendall@example.com', slug: 'tool', label: 'Tool', reason: 'weekly report', status: 'pending' }],
    outgoing: [],
    granted: [{ slug: 'tool', label: 'Tool', borrower_email: 'robin@example.com', granted_by: 'alex@example.com', since: 1 }],
  }
  await open()
  expect(await screen.findByText('“weekly report”')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
  await waitFor(() => expect(calls.map(c => c.url).join()).toContain('/borrow-requests/ar_9/approve'))
  const back = screen.getByRole('button', { name: 'Take back Tool from robin@example.com' })
  await waitFor(() => expect(back.hasAttribute('disabled')).toBe(false))
  fireEvent.click(back)
  await waitFor(() => expect(calls.at(-1)).toEqual({ url: expect.stringContaining('/connections/tool/take-back'), method: 'POST', body: { email: 'robin@example.com' } }))
})

it('says so when a running app may still have the sign-in', async () => {
  access = { tool: { can_change: true } }
  const said = [{ ok: true, warning: 'An app that uses it could not be restarted' }, { ok: true }]
  answer = (u, m) => m === 'PATCH' && u.includes('/sharing') ? json(said.shift()) : null
  await open()
  fireEvent.click(await screen.findByRole('button', { name: 'Only me' }))
  expect((await screen.findByRole('alert')).textContent).toContain('could not be restarted')
  await waitFor(() => expect(screen.getByRole('button', { name: 'Only me' }).getAttribute('aria-pressed')).toBe('true'))
  fireEvent.click(screen.getByRole('button', { name: 'Anyone in my org' }))
  await waitFor(() => expect(calls).toHaveLength(2))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Anyone in my org' }).getAttribute('aria-pressed')).toBe('true'))
  await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
})

it('stops saying it is waiting once the owner has answered', async () => {
  access = { tool: { can_change: false, state: 'ask', owner: 'alex@example.com' } }
  answer = (u, m) => {
    if (m !== 'POST' || !u.includes('request-borrow')) return null
    // The owner was quick: the page's next read already has the answer.
    access = { tool: { can_change: false, state: 'approved', owner: 'alex@example.com' } }
    return json({ request: { id: 'ar_1', status: 'pending' } }, 201)
  }
  await open()
  fireEvent.click(await screen.findByRole('button', { name: 'Ask to use it' }))
  fireEvent.click(screen.getByRole('button', { name: 'Send request' }))
  expect(await screen.findByText(/said yes: you can use the shared Tool sign-in/)).toBeTruthy()
  expect(screen.queryByText(/Waiting for/)).toBeNull()
})
