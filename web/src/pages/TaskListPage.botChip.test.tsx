import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import { TaskListPage } from './TaskListPage'
import { resetLabsCache } from './bots/labs'

/* "On tasks list page there should be little indicator if a task is part of a
 * bot and what bot it is part of and it's a hyperlink to the bot page"
 * (Avery). */

const TASKS = [
  { task_number: 42, title: 'Weekly plan draft', status: 'done', last_active_at: '2026-11-30T20:00:00Z' },
  { task_number: 43, title: 'Unrelated thread', status: 'done', last_active_at: '2026-11-30T19:00:00Z' },
]

function stubFetch(labs: boolean) {
  const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.includes('/api/labs')) return new Response(JSON.stringify({ labs_bots: labs }))
    if (url.includes('/api/bots/task-index')) {
      return new Response(JSON.stringify({ tasks: { '42': { slug: 'marketing', name: 'Marketing', role: 'team' } } }))
    }
    if (/\/api\/tasks(\?|$)/.test(url)) return new Response(JSON.stringify({ tasks: TASKS }))
    if (/\/api\/me(\?|$)/.test(url)) return new Response(JSON.stringify({ email: 'a@example.com', name: 'A' }))
    return new Response('[]')
  })
  return spy
}

beforeEach(() => { localStorage.setItem('echo:onboarding-tour:v1', '1'); resetLabsCache() })
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

it('a bot thread shows a chip naming its bot that opens the bot page', async () => {
  stubFetch(true)
  render(
    <MemoryRouter initialEntries={['/tasks']}>
      <Routes>
        <Route path="/tasks" element={<TaskListPage />} />
        <Route path="/bots/:slug" element={<p>bot page</p>} />
        <Route path="/tasks/:n" element={<p>thread page</p>} />
      </Routes>
    </MemoryRouter>,
  )
  const chip = await screen.findByRole('link', { name: 'Open the Marketing bot' })
  expect(chip.textContent).toBe('Marketing')
  expect(chip.getAttribute('href')).toMatch(/bots\/marketing$/)
  expect(document.querySelectorAll('[data-task-bot]').length).toBe(1)
  fireEvent.pointerDown(chip)
  fireEvent.pointerUp(chip)
  fireEvent.click(chip)
  await waitFor(() => expect(screen.getByText('bot page')).toBeTruthy())
  expect(screen.queryByText('thread page')).toBeNull()
})

it('no chips, and no index request, when Bots is off', async () => {
  const spy = stubFetch(false)
  render(<MemoryRouter><TaskListPage /></MemoryRouter>)
  await screen.findByText('Weekly plan draft')
  await new Promise(r => setTimeout(r, 20))
  expect(document.querySelector('[data-task-bot]')).toBeNull()
  expect(spy.mock.calls.some(c => String(c[0]).includes('task-index'))).toBe(false)
})
