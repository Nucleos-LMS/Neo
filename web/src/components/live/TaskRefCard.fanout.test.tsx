import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { TaskRefCard, loadTaskCard, resetTaskRefCache } from './TaskRefCard'
import { couldBeTask, noteTasks, resetKnownTasks, KNOWN_TASK_SLACK } from '../../lib/knownTasks'

/** Opening one long task fired 85 /card lookups, 64 of them 404s. */

function stubApi(real: number[]) {
  const calls: string[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      calls.push(url)
      if (url.endsWith('/api/tasks')) {
        return new Response(JSON.stringify({ tasks: real.map(n => ({ task_number: n, title: `T${n}` })) }))
      }
      const m = /\/api\/tasks\/(\d+)\/card$/.exec(url)
      if (m && real.includes(Number(m[1]))) {
        const n = Number(m[1])
        return new Response(JSON.stringify({ task_number: n, title: `Task title ${n}`, subtitle: null, icon_url: null, status: null, msg_count: 3 }))
      }
      return new Response(JSON.stringify({ error: 'not_found' }), { status: 404 })
    }),
  )
  return calls
}

beforeEach(() => {
  resetKnownTasks()
  resetTaskRefCache()
})
afterEach(() => vi.unstubAllGlobals())

describe('knownTasks bound', () => {
  it('refuses only numbers past the highest seen task plus slack', () => {
    expect(couldBeTask(9999)).toBe(true) // nothing seen: never refuse
    noteTasks([100, 4262])
    expect(couldBeTask(4262 + KNOWN_TASK_SLACK)).toBe(true)
    expect(couldBeTask(4262 + KNOWN_TASK_SLACK + 1)).toBe(false)
    expect(couldBeTask(6105)).toBe(false)
  })
})

describe('TaskRefCard fan-out', () => {
  it('fetches each number at most once per page, never above the bound, and remembers 404s', async () => {
    const calls = stubApi([4100, 4200])
    noteTasks([4100, 4200])
    const nums = [4100, 4200, 2347, 6105, 6131, 4100, 2347, 6105]
    const results = await Promise.all(nums.map(n => loadTaskCard(n)))
    expect(results.map(r => r?.task_number ?? null)).toEqual([4100, 4200, null, null, null, 4100, null, null])
    // Again, later in the page: all answered from the cache.
    await Promise.all(nums.map(n => loadTaskCard(n)))
    const cardCalls = calls.filter(c => c.includes('/card'))
    expect(cardCalls.sort()).toEqual(['/api/tasks/2347/card', '/api/tasks/4100/card', '/api/tasks/4200/card'])
  })

  it('loads the task list once when none has been seen, then applies the bound', async () => {
    const calls = stubApi([10, 20])
    await Promise.all([loadTaskCard(20), loadTaskCard(5000), loadTaskCard(10)])
    expect(calls.filter(c => c.endsWith('/api/tasks')).length).toBe(1)
    expect(calls.filter(c => c.includes('/card')).sort()).toEqual(['/api/tasks/10/card', '/api/tasks/20/card'])
  })

  it('a transient failure is not remembered', async () => {
    noteTasks([50])
    let n = 0
    vi.stubGlobal('fetch', vi.fn(async () => (++n === 1 ? new Response('{}', { status: 500 }) : new Response(JSON.stringify({ task_number: 50, title: 'ok' })))))
    expect(await loadTaskCard(50)).toBeNull()
    expect((await loadTaskCard(50))?.title).toBe('ok')
  })

  it('renders the card for a real task and nothing for a non-task', async () => {
    stubApi([4100])
    noteTasks([4100])
    render(
      <MemoryRouter>
        <TaskRefCard taskNumber={4100} />
        <TaskRefCard taskNumber={6105} />
      </MemoryRouter>,
    )
    await waitFor(() => expect(screen.getByText('Task title 4100')).toBeTruthy())
    expect(screen.queryByText('#6105')).toBeNull()
  })
})
