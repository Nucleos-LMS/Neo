/* "Search with AI — Ask Neo": only a FINISHED search that found
 * nothing offers it, and tapping it opens a NEW thread seeded with the query
 * through the same force_new seeded-chat path Home's Ask Neo uses. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import * as api from '../lib/api'
import { TaskListPage } from './TaskListPage'
import { askNeoSearchPrompt, showAskNeo } from '../lib/searchAskNeo'

const TASK = { task_number: 7, title: 'Quarterly plan', status: 'done' } as unknown as api.TaskSummary

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  vi.useFakeTimers({ shouldAdvanceTime: true })
  vi.spyOn(api, 'getTasks').mockResolvedValue({ tasks: [TASK] })
  vi.spyOn(api, 'getMe').mockRejectedValue(new Error('no'))
  vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response('[]', { status: 200 }))
})
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  localStorage.clear()
})

function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/tasks']}>
      <Routes>
        <Route path="/tasks" element={<TaskListPage />} />
        <Route path="/tasks/:n" element={<p data-testid="opened" />} />
      </Routes>
    </MemoryRouter>,
  )
}

async function search(q: string) {
  const box = await screen.findByRole('searchbox', { name: 'Search tasks' })
  fireEvent.change(box, { target: { value: q } })
  await act(async () => { await vi.advanceTimersByTimeAsync(500) })
}

it('a search with no results offers Ask Neo, and it opens a NEW seeded thread', async () => {
  vi.spyOn(api, 'searchTasks').mockResolvedValue({ task_numbers: [] })
  const create = vi.spyOn(api, 'createTask').mockResolvedValue({ task_number: 99 })
  const post = vi.spyOn(api, 'postMessage').mockResolvedValue({ ok: true } as never)
  renderPage()
  await search('bananas invoice')
  const btn = await screen.findByRole('button', { name: /Search with AI — Ask Neo/ })
  await act(async () => { fireEvent.click(btn) })
  expect(create).toHaveBeenCalledTimes(1)
  expect(post).toHaveBeenCalledWith(99, 'Search my tasks, mail and notes for: "bananas invoice"', { forceNew: true })
  expect(await screen.findByTestId('opened')).toBeTruthy()
})

it('no Ask Neo when the search found something', async () => {
  vi.spyOn(api, 'searchTasks').mockResolvedValue({ task_numbers: [7] })
  renderPage()
  await search('quarterly')
  expect(await screen.findByText(/1 result for/)).toBeTruthy()
  expect(screen.queryByTestId('search-ask-neo')).toBeNull()
})

it('no Ask Neo while the search is still running, nor for an empty box', async () => {
  vi.spyOn(api, 'searchTasks').mockImplementation(() => new Promise(() => {}))
  renderPage()
  await screen.findByRole('searchbox', { name: 'Search tasks' })
  expect(screen.queryByTestId('search-ask-neo')).toBeNull()
  await search('pending thing')
  expect(screen.queryByTestId('search-ask-neo')).toBeNull()
})

it('an earlier empty result does not offer Ask Neo while the NEXT search runs', async () => {
  const st = vi.spyOn(api, 'searchTasks').mockResolvedValueOnce({ task_numbers: [] })
  renderPage()
  await search('first')
  expect(await screen.findByTestId('search-ask-neo')).toBeTruthy()
  st.mockImplementation(() => new Promise(() => {}))
  await search('second')
  expect(screen.queryByTestId('search-ask-neo')).toBeNull()
})

it('showAskNeo: finished, non-empty, zero rows only', () => {
  expect(showAskNeo('x', [], false, 0)).toBe(true)
  expect(showAskNeo('  ', [], false, 0)).toBe(false)
  expect(showAskNeo('x', null, false, 0)).toBe(false)
  expect(showAskNeo('x', [], true, 0)).toBe(false)
  expect(showAskNeo('x', [3], false, 1)).toBe(false)
  expect(askNeoSearchPrompt('  foo ')).toBe('Search my tasks, mail and notes for: "foo"')
})
