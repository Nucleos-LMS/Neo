import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { TaskListPage } from './TaskListPage'
import { resetLabsCache } from './bots/labs'
import { resetHideBotTasksSync } from '../lib/hideBotTasks'

/* Avery: "option to hide bot tasks. I want to toggle it on for my
 * account, it just means they are hidden on the top level not while searching
 * tasks list". */

const TASKS = [
  { task_number: 42, title: 'Weekly plan draft', status: 'done', last_active_at: '2026-11-30T20:00:00Z' },
  { task_number: 43, title: 'Unrelated thread', status: 'done', last_active_at: '2026-11-30T19:00:00Z' },
  { task_number: 44, title: 'Marketing bot home', status: 'done', last_active_at: '2026-11-30T18:00:00Z' },
]

function stubFetch(opts: { hideSetting?: boolean } = {}) {
  const patches: Record<string, unknown>[] = []
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    if (url.includes('/api/labs')) return new Response(JSON.stringify({ labs_bots: true }))
    if (url.includes('/api/bots/task-index')) {
      return new Response(JSON.stringify({ tasks: {
        '42': { slug: 'marketing', name: 'Marketing', role: 'team' },
        '44': { slug: 'marketing', name: 'Marketing', role: 'home' },
      } }))
    }
    if (url.includes('/api/tasks/search')) return new Response(JSON.stringify({ task_numbers: [42, 43] }))
    if (/\/api\/settings(\?|$)/.test(url)) {
      if (init?.method === 'PATCH') {
        patches.push(JSON.parse(String(init.body)))
        return new Response(JSON.stringify({ ok: true, settings: {} }))
      }
      return new Response(JSON.stringify({
        settings: opts.hideSetting === undefined ? {} : { task_list_hide_bots: opts.hideSetting },
      }))
    }
    if (/\/api\/tasks(\?|$)/.test(url)) return new Response(JSON.stringify({ tasks: TASKS }))
    if (/\/api\/me(\?|$)/.test(url)) return new Response(JSON.stringify({ email: 'a@example.com', name: 'A' }))
    return new Response('[]')
  })
  return patches
}

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  resetLabsCache()
  resetHideBotTasksSync()
})
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

const renderList = () => render(<MemoryRouter><TaskListPage /></MemoryRouter>)
const toggle = () => document.querySelector('[data-hide-bots-toggle]') as HTMLButtonElement | null

it('the toggle hides bot WORKER threads from the root list, keeps the bot home thread, and saves per account', async () => {
  const patches = stubFetch()
  renderList()
  await screen.findByText('Weekly plan draft')
  expect(screen.getByText('Unrelated thread')).toBeTruthy()
  const btn = await screen.findByRole('button', { name: 'Hide bot workers' })
  expect(btn.getAttribute('aria-pressed')).toBe('false')

  fireEvent.click(btn)
  await waitFor(() => expect(screen.queryByText('Weekly plan draft')).toBeNull())
  expect(screen.getByText('Unrelated thread')).toBeTruthy()
  // The bot's parent (home) thread is never hidden.
  expect(screen.getByText('Marketing bot home')).toBeTruthy()
  expect(toggle()?.getAttribute('aria-pressed')).toBe('true')
  await waitFor(() => expect(patches).toContainEqual({ task_list_hide_bots: true }))

  fireEvent.click(toggle()!)
  await screen.findByText('Weekly plan draft')
  expect(screen.getByText('Unrelated thread')).toBeTruthy()
  await waitFor(() => expect(patches).toContainEqual({ task_list_hide_bots: false }))
})

it('a saved setting hides bot threads on load, but a search still finds them', async () => {
  stubFetch({ hideSetting: true })
  renderList()
  await screen.findByText('Unrelated thread')
  await waitFor(() => expect(toggle()?.getAttribute('aria-pressed')).toBe('true'))
  expect(screen.queryByText('Weekly plan draft')).toBeNull()
  expect(screen.getByText('Marketing bot home')).toBeTruthy()

  fireEvent.change(screen.getByPlaceholderText('Search tasks by meaning…'), { target: { value: 'plan' } })
  await screen.findByText('Weekly plan draft', undefined, { timeout: 3000 })
  expect(screen.getByText('Unrelated thread')).toBeTruthy()
  expect(toggle()).toBeNull()
})
