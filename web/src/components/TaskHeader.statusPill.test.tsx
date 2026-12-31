/* The header said a green "done" while the
 * progress card under it said "Job alive". A live detach job (or pane run)
 * means the thread's work is not done, whatever the turn says. */
import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import type { TaskWorkerItem, TaskWorkers } from '../lib/api'

const getTaskWorkers = vi.fn()
vi.mock('../lib/api', async (orig) => {
  const real = await orig<typeof import('../lib/api')>()
  return { ...real, getTaskWorkers: (...a: unknown[]) => getTaskWorkers(...a) }
})
import { TaskHeader } from './TaskHeader'
import { pillState } from './workers/backgroundWork'

const NOW = 1_800_000_000
const job = (status: TaskWorkerItem['status'], kind: TaskWorkerItem['kind'] = 'job'): TaskWorkerItem => ({
  id: `${kind}-1`, kind, name: 'sweep', status, started_at: NOW - 20, last_activity_at: NOW,
  last_line: null, cost_usd: null, device: null, tab: null, stoppable: true,
})
const resp = (items: TaskWorkerItem[]): TaskWorkers => ({
  task_number: 7, scan_failed: false, workers: [], inflight: false, items, now: NOW,
})

afterEach(() => getTaskWorkers.mockReset())

const pill = () => document.querySelector('[aria-label$="Neo is online"]') as HTMLElement

it('a finished turn with a live detached job does not say "done"', async () => {
  getTaskWorkers.mockResolvedValue(resp([job('running')]))
  render(<MemoryRouter><TaskHeader taskNumber={7} title="t" status="done" onToggleStar={() => {}} /></MemoryRouter>)
  await waitFor(() => expect(pill().textContent).toContain('job running'))
  expect(pill().textContent).not.toMatch(/\bdone\b/)
})

it('once the job has finished the pill says done again', async () => {
  getTaskWorkers.mockResolvedValue(resp([job('done')]))
  render(<MemoryRouter><TaskHeader taskNumber={8} title="t" status="done" onToggleStar={() => {}} /></MemoryRouter>)
  await waitFor(() => expect(getTaskWorkers).toHaveBeenCalled())
  await new Promise(r => setTimeout(r, 20))
  expect(pill().textContent).toContain('done')
  expect(screen.queryByText('job running')).toBeNull()
})

it('the turn itself is not background work', () => {
  expect(pillState('done', 0)).toEqual({ key: 'done', label: 'done' })
  expect(pillState('pending', 2).key).toBe('pending')
  expect(pillState('done', 2)).toEqual({ key: 'background', label: '2 jobs running' })
})
