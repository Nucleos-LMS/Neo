import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { TaskListPage } from './TaskListPage'

/* The lane's "+" New button rendered greyed out while viewing a
 * fresh "New conversation". `creating` was cleared only on failure, and the
 * lane stays mounted when New navigates to the new thread — so the button
 * stayed `disabled` (opacity-50) for as long as the lane lived. New must
 * never look disabled; on an empty thread it focuses the composer. */

const rows = [
  { task_number: 7, title: 'Older work', status: 'done', msg_count: 4 },
  { task_number: 8, title: 'New conversation', status: 'open', msg_count: 0 },
]
let posts = 0

beforeEach(() => {
  posts = 0
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = String(input)
    if ((init?.method || 'GET').toUpperCase() === 'POST' && /\/api\/tasks\/?(\?|$)/.test(url)) {
      posts += 1
      return new Response(JSON.stringify({ task_number: 9 }), { status: 200 })
    }
    if (/\/api\/me\/?(\?|$)/.test(url)) return new Response(JSON.stringify({ email: 'owner@example.com', role: 'super_admin' }), { status: 200 })
    if (/\/api\/tasks\/?(\?|$)/.test(url)) return new Response(JSON.stringify({ tasks: rows }), { status: 200 })
    return new Response('[]', { status: 200 })
  })
})
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

function lane(at: string) {
  return render(
    <MemoryRouter initialEntries={[at]}>
      <Routes><Route path="/tasks/:taskNumber" element={<><TaskListPage inLane /><textarea data-composer-input="" /></>} /></Routes>
    </MemoryRouter>,
  )
}

it('New stays usable after it creates a thread (the lane stays mounted)', async () => {
  lane('/tasks/7')
  const nb = screen.getByRole('button', { name: 'New conversation' }) as HTMLButtonElement
  await act(async () => { fireEvent.click(nb) })
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })
  expect(posts).toBe(1)
  const after = screen.getByRole('button', { name: 'New conversation' }) as HTMLButtonElement
  expect(after.disabled).toBe(false)
  expect(after.getAttribute('aria-busy')).toBeNull()
})

it('New is never rendered disabled, even mid-create', async () => {
  lane('/tasks/7')
  const nb = screen.getByRole('button', { name: 'New conversation' }) as HTMLButtonElement
  expect(nb.disabled).toBe(false)
  expect(nb.hasAttribute('disabled')).toBe(false)
})

it('on an empty fresh thread, New focuses the composer instead of minting another', async () => {
  lane('/tasks/8')
  await screen.findByText('Older work')
  const nb = screen.getByRole('button', { name: 'New conversation' })
  await act(async () => { fireEvent.click(nb) })
  expect(posts).toBe(0)
  expect(document.activeElement?.hasAttribute('data-composer-input')).toBe(true)
})

/* Audit #7: during a promotion restart POST /api/tasks hangs
 * until nginx gives up. `creating` stayed true the whole time, so every
 * further tap on New was silently ignored — the button "did nothing". A
 * create that hangs is abandoned after a bounded wait and New works again. */
it('a create that hangs does not swallow the next tap on New', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  try {
    let hung = 0
    ;(globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if ((init?.method || 'GET').toUpperCase() === 'POST' && /\/api\/tasks\/?(\?|$)/.test(url)) {
        hung += 1
        return new Promise<Response>((_, reject) => {
          init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
        })
      }
      if (/\/api\/me\/?(\?|$)/.test(url)) return new Response(JSON.stringify({ email: 'owner@example.com', role: 'super_admin' }), { status: 200 })
      if (/\/api\/tasks\/?(\?|$)/.test(url)) return new Response(JSON.stringify({ tasks: rows }), { status: 200 })
      return new Response('[]', { status: 200 })
    })
    lane('/tasks/7')
    const nb = screen.getByRole('button', { name: 'New conversation' })
    await act(async () => { fireEvent.click(nb) })
    expect(hung).toBe(1)
    await act(async () => { vi.advanceTimersByTime(20_000) })
    await act(async () => { await Promise.resolve() })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'New conversation' })) })
    expect(hung).toBe(2)
  } finally {
    vi.useRealTimers()
  }
})
