// Opening a thread you aren't on (Avery opened one): a clear
// "You don't have access" screen with ONLY the title and a Request-access
// button — no status pill, model picker, star, messages or composer — and a
// failed / no-access load is never cached as an empty thread.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { TaskChatPage } from './TaskChatPage'
import { TabsProvider } from '../lib/tabs'
import { getCached, setCached } from '../lib/swr'

const N = 4078
type Handler = (url: string, init?: RequestInit) => { status: number; body: unknown }
let handler: Handler
const calls: { url: string; method: string; body?: string }[] = []

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

beforeEach(() => {
  cleanup()
  calls.length = 0
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    calls.push({ url, method: init?.method ?? 'GET', body: init?.body as string | undefined })
    const r = handler(url, init)
    return json(r.status, r.body)
  }))
})

const NO_ACCESS = { error: 'task_no_access', task_number: N, title: 'Q4 pricing rollout', request: null }

function mount() {
  return render(
    <MemoryRouter initialEntries={[`/tasks/${N}`]}><TabsProvider>
      <Routes><Route path="/tasks/:taskNumber" element={<TaskChatPage />} /></Routes>
    </TabsProvider></MemoryRouter>,
  )
}

const isDetail = (url: string) => new RegExp(`/api/tasks/${N}(\\?|$)`).test(url)

describe('thread you are not on', () => {
  it('shows only the title and a Request access button, then "Request sent to"', async () => {
    handler = (url, init) => {
      if (isDetail(url)) return { status: 403, body: NO_ACCESS }
      if (url.endsWith('/api/access-requests') && init?.method === 'POST') {
        return { status: 200, body: { ok: true, request_id: 'ar_1', status: 'pending', owner_name: 'Alex Rivera' } }
      }
      return { status: 404, body: { error: 'not_found' } }
    }
    const { container } = mount()
    await screen.findByText("You don't have access to this thread")
    expect(screen.getByText('Q4 pricing rollout')).toBeTruthy()
    // None of the thread chrome.
    expect(container.querySelector('textarea')).toBeNull()
    expect(screen.queryByText("Couldn't load this task")).toBeNull()
    expect(container.querySelector('[data-hdr-wrap]')).toBeNull()
    const btn = screen.getByRole('button', { name: 'Request access' })
    await act(async () => { fireEvent.click(btn) })
    await screen.findByText('Request sent to Alex Rivera')
    expect((screen.getByRole('button', { name: 'Request sent' }) as HTMLButtonElement).disabled).toBe(true)
    const post = calls.find(c => c.method === 'POST')!
    expect(JSON.parse(post.body!)).toEqual({ resource: 'thread', id: String(N) })
    // No polling of a thread it may not see.
    expect(calls.some(c => c.url.includes('/messages'))).toBe(false)
  })

  it('shows an existing pending request on load, button disabled', async () => {
    handler = url => isDetail(url)
      ? { status: 403, body: { ...NO_ACCESS, request: { id: 'ar_1', status: 'pending', owner_name: 'Alex Rivera' } } }
      : { status: 404, body: { error: 'not_found' } }
    mount()
    await screen.findByText('Request sent to Alex Rivera')
    expect((screen.getByRole('button', { name: 'Request sent' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('a 403 on revalidate clears cached content and never re-caches it', async () => {
    setCached(`task:${N}`, {
      task: { task_number: N, title: 'Cached thread', status: 'done' },
      messages: [{ id: 1, kind: 'message', body: 'cached secret', author: 'echo' }],
      last_id: 1, is_live: false,
    })
    handler = url => isDetail(url)
      ? { status: 403, body: NO_ACCESS }
      : { status: 404, body: { error: 'not_found' } }
    mount()
    await screen.findByText("You don't have access to this thread")
    expect(screen.queryByText('cached secret')).toBeNull()
    expect(getCached(`task:${N}`)).toBeUndefined()
    // Reopen: still the gate, never an empty normal-looking thread.
    cleanup()
    const { container } = mount()
    await screen.findByText("You don't have access to this thread")
    expect(container.querySelector('textarea')).toBeNull()
    expect(getCached(`task:${N}`)).toBeUndefined()
  })

  it('a missing thread gets its own not-found screen, and is not cached either', async () => {
    handler = () => ({ status: 404, body: { error: 'not_found' } })
    const { container } = mount()
    await screen.findByText('Thread not found')
    expect(screen.queryByText("You don't have access to this thread")).toBeNull()
    expect(container.querySelector('textarea')).toBeNull()
    await waitFor(() => expect(getCached(`task:${N}`)).toBeUndefined())
  })
})
