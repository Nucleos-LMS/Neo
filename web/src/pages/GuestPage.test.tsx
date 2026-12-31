import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { GuestPage } from './GuestPage'

// The guest page must only ever talk to /api/guest/* — never the signed-in
// API (whose 401 handler bounces to /login).
describe('GuestPage', () => {
  const calls: string[] = []
  let verified = false
  beforeEach(() => {
    calls.length = 0
    verified = false
    window.history.replaceState(null, '', '/app/guest#t=tok123')
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      calls.push(`${init?.method ?? 'GET'} ${url}`)
      const json = (b: unknown, status = 200) =>
        new Response(JSON.stringify(b), { status, headers: { 'Content-Type': 'application/json' } })
      if (url === '/api/guest/open') return json({ ok: true, verified: false, email_hint: 'p***@outside.test' })
      if (url === '/api/guest/code/send') return json({ ok: true, sent_to: 'p***@outside.test' })
      if (url === '/api/guest/code/verify') { verified = true; return json({ ok: true }) }
      if (url === '/api/guest/task') {
        return verified
          ? json({ task_number: 7, title: 'Quarterly plan', shared_by: 'alex', viewer: 'x', assistant_name: 'Neo',
                   read_only: true, messages: [{ id: 1, role: 'assistant', name: '', body: 'Hello **there**', created_at: 1, attachments: [] }] })
          : json({ error: 'code_required' }, 401)
      }
      return json({ error: 'unexpected' }, 500)
    }))
  })
  afterEach(() => { vi.unstubAllGlobals() })

  it('opens, asks for the code, then shows the thread read-only', async () => {
    render(<GuestPage />)
    await screen.findByText(/Confirm it's you/)
    expect(window.location.hash).toBe('') // token scrubbed from the address bar
    fireEvent.click(screen.getByText('Email me a code'))
    const input = await screen.findByLabelText('Six-digit code')
    fireEvent.change(input, { target: { value: '123456' } })
    fireEvent.click(screen.getByText('Continue'))
    await screen.findByText('Quarterly plan')
    await waitFor(() => expect(screen.getByText(/read-only/)).toBeTruthy())
    expect(calls.every(c => c.split(' ')[1].startsWith('/api/guest/'))).toBe(true)
    expect(calls[0]).toBe('POST /api/guest/open')
  })
})
