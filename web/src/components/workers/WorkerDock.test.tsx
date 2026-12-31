/* On desktop the Workers panel DOCKS into an in-flow column of the
 * app layout (so the thread shifts), never a fixed overlay; on phone width it
 * stays a fixed bottom sheet. */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { TaskWorkers } from '../../lib/api'

const getTaskWorkers = vi.fn()
vi.mock('../../lib/api', async (orig) => {
  const real = await orig<typeof import('../../lib/api')>()
  return { ...real, getTaskWorkers: (...a: unknown[]) => getTaskWorkers(...a), stopTaskWorker: vi.fn(async () => ({ ok: true })) }
})
import { WorkerHeaderButton } from './WorkerPanel'
import { WorkerDockColumn, setWorkerDockTask, useWorkerDockTask } from './WorkerDock'

const EMPTY: TaskWorkers = { task_number: 7, scan_failed: false, workers: [], inflight: false, items: [], now: 1 }

afterEach(() => { getTaskWorkers.mockReset(); act(() => setWorkerDockTask(null)) })

function Scene({ vw, task = 7 }: { vw: number; task?: number }) {
  return (
    <div data-testid="row">
      <div data-testid="page"><WorkerHeaderButton taskNumber={task} /></div>
      <WorkerDockColumn taskNumber={task} vw={vw} />
    </div>
  )
}

describe('Worker panel docking', () => {
  it('desktop: opening reserves an in-flow column and the panel renders inside it, not fixed', async () => {
    getTaskWorkers.mockResolvedValue(EMPTY)
    const { container } = render(<Scene vw={1366} />)
    expect(container.querySelector('[data-worker-dock]')).toBeNull()
    fireEvent.click(await screen.findByRole('button', { name: /^Workers/ }))
    await waitFor(() => expect(screen.getByTestId('worker-panel').dataset.docked).toBe('true'))
    const col = container.querySelector('[data-worker-dock]')!
    const panel = screen.getByTestId('worker-panel')
    expect(col).not.toBeNull()
    expect(col.contains(panel)).toBe(true)
    expect(panel.className).not.toMatch(/\bfixed\b/)
    expect(col.className).not.toMatch(/\bfixed\b/)
    expect(screen.queryByTestId('worker-backdrop')).toBeNull()
  })

  it('closing releases the column so the thread gets its width back', async () => {
    getTaskWorkers.mockResolvedValue(EMPTY)
    const { container } = render(<Scene vw={1366} />)
    fireEvent.click(await screen.findByRole('button', { name: /^Workers/ }))
    await waitFor(() => expect(container.querySelector('[data-worker-dock]')).not.toBeNull())
    fireEvent.click(screen.getByRole('button', { name: 'Close workers panel' }))
    await waitFor(() => expect(container.querySelector('[data-worker-dock]')).toBeNull())
    expect(screen.queryByTestId('worker-panel')).toBeNull()
  })

  it('phone width: no column, the panel stays a fixed sheet', async () => {
    getTaskWorkers.mockResolvedValue(EMPTY)
    const { container } = render(<Scene vw={390} />)
    fireEvent.click(await screen.findByRole('button', { name: /^Workers/ }))
    const panel = await screen.findByTestId('worker-panel')
    expect(container.querySelector('[data-worker-dock]')).toBeNull()
    expect(panel.dataset.docked).toBe('false')
    expect(panel.className).toMatch(/\bfixed\b/)
  })

  it('a column for another thread never claims this thread\'s panel', () => {
    function Probe() { return <span data-testid="t">{String(useWorkerDockTask())}</span> }
    const { container } = render(<><Probe /><WorkerDockColumn taskNumber={8} vw={1366} /></>)
    act(() => setWorkerDockTask(7))
    expect(screen.getByTestId('t').textContent).toBe('7')
    expect(container.querySelector('[data-worker-dock]')).toBeNull()
  })

  it('the count badge uses the theme-aware on-blue label, not text-white', async () => {
    getTaskWorkers.mockResolvedValue({ ...EMPTY, items: [{ id: 'j', kind: 'job', name: 'j', status: 'running', started_at: 0,
      last_activity_at: 1, last_line: null, cost_usd: null, device: null, tab: null, stoppable: true }] })
    const { container } = render(<Scene vw={1366} />)
    await waitFor(() => expect(container.querySelector('[data-worker-badge]')).not.toBeNull())
    const badge = container.querySelector('[data-worker-badge]')!
    expect(badge.className).toMatch(/\btext-on-blue\b/)
    expect(badge.className).not.toMatch(/\btext-white\b/)
  })
})
