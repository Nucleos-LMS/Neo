/* Task worker panel: sort order, empty / scan_failed states and
 * the header badge. */
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { TaskWorkerItem, TaskWorkers } from '../../lib/api'
import { panelState, sortWorkers, workerBadge } from './model'

const getTaskWorkers = vi.fn()
vi.mock('../../lib/api', async (orig) => {
  const real = await orig<typeof import('../../lib/api')>()
  return { ...real, getTaskWorkers: (...a: unknown[]) => getTaskWorkers(...a), stopTaskWorker: vi.fn(async () => ({ ok: true })) }
})
import { WorkerHeaderButton, WorkerPanel } from './WorkerPanel'

const NOW = 1_800_000_000
function item(id: string, status: TaskWorkerItem['status'], act: number, extra: Partial<TaskWorkerItem> = {}): TaskWorkerItem {
  return { id, kind: 'job', name: id, status, started_at: act - 10, last_activity_at: act, last_line: null,
    cost_usd: null, device: null, tab: null, stoppable: true, ...extra }
}
function resp(items: TaskWorkerItem[] | undefined, extra: Partial<TaskWorkers> = {}): TaskWorkers {
  return { task_number: 7, scan_failed: false, workers: [], inflight: false, items, now: NOW, ...extra }
}

afterEach(() => { getTaskWorkers.mockReset() })

describe('sortWorkers', () => {
  it('puts live before finished, needs-you first, newest activity first', () => {
    const out = sortWorkers([
      item('done-new', 'done', NOW - 1),
      item('run-old', 'running', NOW - 500),
      item('fail', 'failed', NOW - 50),
      item('run-new', 'running', NOW - 5),
      item('wait', 'waiting_you', NOW - 900),
      item('hung', 'possibly_hung', NOW - 2000),
      item('q', 'queued', NOW - 3),
    ]).map(i => i.id)
    expect(out).toEqual(['wait', 'hung', 'run-new', 'run-old', 'q', 'done-new', 'fail'])
  })
})

describe('panelState', () => {
  it('is empty when the server lists nothing', () => {
    expect(panelState(resp([])).kind).toBe('empty')
  })
  it('fails closed: scan_failed, items_error or a missing items list never reads as empty', () => {
    expect(panelState(resp([], { scan_failed: true })).kind).toBe('scan_failed')
    expect(panelState(resp([], { items_error: 'items_unavailable' })).kind).toBe('scan_failed')
    expect(panelState(resp(undefined)).kind).toBe('scan_failed')
  })
})

describe('workerBadge', () => {
  const pick = (b: ReturnType<typeof workerBadge>) => ({ count: b.count, tone: b.tone, label: b.label })
  it('counts live workers, blue when only running', () => {
    expect(pick(workerBadge(resp([item('a', 'running', NOW), item('b', 'queued', NOW), item('c', 'done', NOW)]))))
      .toEqual({ count: 2, tone: 'running', label: 'Workers: 2 running' })
  })
  it('turns alert on waiting_you or possibly_hung, and names it', () => {
    const w = workerBadge(resp([item('a', 'running', NOW), item('w', 'waiting_you', NOW)]))
    expect(w.tone).toBe('alert')
    expect(w.label).toBe('Workers: 1 running, 1 waiting on you')
    const h = workerBadge(resp([item('h', 'possibly_hung', NOW)]))
    expect(h.tone).toBe('alert')
    expect(h.label).toBe('Workers: 1 possibly hung')
  })
  it('alerts on a failure that nothing followed, naming it beside a healthy job', () => {
    const fail = item('f', 'failed', NOW - 100, { started_at: NOW - 200, finished_at: NOW - 100 })
    const oldRun = item('r', 'running', NOW, { started_at: NOW - 500 })
    const b = workerBadge(resp([oldRun, fail]))
    expect(pick(b)).toEqual({ count: 1, tone: 'alert', label: 'Workers: 1 running, 1 failed recently' })
    expect(b.label).not.toMatch(/needs attention/)
    expect(pick(workerBadge(resp([fail])))).toEqual({ count: 0, tone: 'alert', label: 'Workers: 1 failed recently' })
  })
  it('does NOT alert on a failure already followed by a newer success', () => {
    // The live case: wp-check failed, then a later job finished fine.
    const fail = item('check', 'failed', NOW - 3600, { started_at: NOW - 4000, finished_at: NOW - 3600 })
    const fixed = item('dock', 'done', NOW - 600, { started_at: NOW - 3000, finished_at: NOW - 600 })
    const run = item('live', 'running', NOW, { started_at: NOW - 1800 })
    expect(pick(workerBadge(resp([run, fixed, fail])))).toEqual({ count: 1, tone: 'running', label: 'Workers: 1 running' })
  })
  it('does NOT alert on a failure followed by a live worker started after it', () => {
    const fail = item('check', 'failed', NOW - 3600, { started_at: NOW - 4000, finished_at: NOW - 3600 })
    const run = item('retry', 'running', NOW, { started_at: NOW - 60 })
    expect(workerBadge(resp([run, fail])).tone).toBe('running')
  })
  it('an older success never hides a newer failure', () => {
    const ok = item('ok', 'done', NOW - 3600, { finished_at: NOW - 3600 })
    const fail = item('f', 'failed', NOW - 60, { finished_at: NOW - 60 })
    expect(workerBadge(resp([ok, fail])).failed).toBe(1)
  })
  it('is none when nothing is live or wrong', () => {
    expect(pick(workerBadge(resp([item('d', 'done', NOW)])))).toEqual({ count: 0, tone: 'none', label: 'Workers' })
    expect(pick(workerBadge(null))).toEqual({ count: 0, tone: 'none', label: 'Workers' })
  })
})

describe('WorkerPanel', () => {
  it('shows "No workers running" when empty', () => {
    render(<WorkerPanel taskNumber={7} data={resp([])} onClose={() => {}} />)
    expect(screen.getByTestId('worker-empty').textContent).toBe('No workers running')
  })
  it('shows "Could not read worker state" on scan_failed', () => {
    render(<WorkerPanel taskNumber={7} data={resp([], { scan_failed: true })} onClose={() => {}} />)
    expect(screen.getByTestId('worker-scan-failed').textContent).toContain('Could not read worker state')
    expect(screen.queryByTestId('worker-empty')).toBeNull()
  })
  it('shows a job cost with what it is, and ">=" when it is a lower bound', () => {
    render(<WorkerPanel taskNumber={7} data={resp([
      item('job:low', 'running', NOW - 5, { cost_usd: 1.2345, cost_lower_bound: true, cost_note: 'Claude calls made through this job\'s claude.' }),
      item('job:whole', 'running', NOW - 6, { cost_usd: 0.5, cost_lower_bound: false }),
      item('job:none', 'running', NOW - 7),
    ])} onClose={() => {}} />)
    const low = screen.getByTestId('worker-tile-job:low').querySelector('[data-testid="tile-cost"]')!
    expect(low.textContent).toBe('≥ $1.23')
    expect(low.getAttribute('title')).toContain("this job's claude")
    expect(low.getAttribute('aria-label')).toMatch(/^at least \$1\.23/)
    expect(screen.getByTestId('worker-tile-job:whole').querySelector('[data-testid="tile-cost"]')!.textContent).toBe('$0.50')
    expect(screen.getByTestId('worker-tile-job:none').querySelector('[data-testid="tile-cost"]')).toBeNull()
  })
  it('renders live tiles in order and collapses finished ones', () => {
    render(<WorkerPanel taskNumber={7} data={resp([
      item('job:done', 'done', NOW - 1), item('job:run', 'running', NOW - 9), item('pane:w', 'waiting_you', NOW - 99, { kind: 'pane', stoppable: false }),
    ])} onClose={() => {}} />)
    const live = screen.getByTestId('worker-live').querySelectorAll('li')
    expect([...live].map(li => li.getAttribute('data-status'))).toEqual(['waiting_you', 'running'])
    expect(screen.queryByTestId('worker-finished')).toBeNull()
    fireEvent.click(screen.getByTestId('worker-finished-toggle'))
    expect(screen.getByTestId('worker-finished').querySelectorAll('li')).toHaveLength(1)
    // A pane run the server did not mark stoppable shows no Stop; the job does.
    expect(screen.getByTestId('worker-tile-pane:w').querySelector('[data-testid="worker-stop"]')).toBeNull()
    expect(screen.getByTestId('worker-tile-job:run').querySelector('[data-testid="worker-stop"]')).not.toBeNull()
  })
})

describe('pane run tile', () => {
  it('shows the device and site chip and a Stop that targets the run', async () => {
    const api = await import('../../lib/api')
    const stop = vi.mocked(api.stopTaskWorker)
    stop.mockClear()
    render(<WorkerPanel taskNumber={7} data={resp([
      item('pane:r1', 'running', NOW - 5, { kind: 'pane', device: 'Test Laptop', tab: 'portal.example.com', stoppable: true, run: 'r1' }),
    ])} onClose={() => {}} />)
    const tile = screen.getByTestId('worker-tile-pane:r1')
    expect(tile.querySelector('[data-testid="tile-device"]')!.textContent).toContain('Test Laptop · portal.example.com')
    fireEvent.click(tile.querySelector('[data-testid="worker-stop"]')!)
    expect(tile.textContent).toContain('Stop this browser run?')
    fireEvent.click(tile.querySelector('[data-testid="worker-stop-confirm"]')!)
    await waitFor(() => expect(stop).toHaveBeenCalledWith(7, 'pane:r1'))
  })
  it('never offers Stop on a pane run unless the server says stoppable', () => {
    render(<WorkerPanel taskNumber={7} data={resp([
      item('pane:r2', 'running', NOW - 5, { kind: 'pane', stoppable: undefined }),
    ])} onClose={() => {}} />)
    expect(screen.getByTestId('worker-tile-pane:r2').querySelector('[data-testid="worker-stop"]')).toBeNull()
  })
})

describe('WorkerHeaderButton', () => {
  it('shows the live count and the alert tone in its badge', async () => {
    getTaskWorkers.mockResolvedValue(resp([item('a', 'running', NOW), item('b', 'running', NOW), item('w', 'waiting_you', NOW)]))
    render(<WorkerHeaderButton taskNumber={7} />)
    await waitFor(() => expect(document.querySelector('[data-worker-badge]')).not.toBeNull())
    const badge = document.querySelector('[data-worker-badge]')!
    expect(badge.textContent).toBe('3')
    expect(badge.getAttribute('data-worker-badge')).toBe('alert')
    expect(screen.getByRole('button', { name: /Workers/ }).getAttribute('aria-label')).toBe('Workers: 2 running, 1 waiting on you')
    fireEvent.click(screen.getByRole('button', { name: /Workers/ }))
    expect(await screen.findByTestId('worker-panel')).toBeTruthy()
  })
  it('shows no badge when nothing is live', async () => {
    getTaskWorkers.mockResolvedValue(resp([]))
    render(<WorkerHeaderButton taskNumber={7} />)
    await waitFor(() => expect(getTaskWorkers).toHaveBeenCalled())
    expect(document.querySelector('[data-worker-badge]')).toBeNull()
  })
})
