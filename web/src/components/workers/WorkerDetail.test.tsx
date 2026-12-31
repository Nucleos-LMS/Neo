/* Worker detail drill-in: a tile opens its worker's detail in
 * place of the list; Back / Escape return to the list with focus on the
 * tile; each section renders only from what the server sent. */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { TaskWorkerDetail, TaskWorkerItem, TaskWorkers } from '../../lib/api'

const getTaskWorkerDetail = vi.fn()
vi.mock('../../lib/api', async (orig) => {
  const real = await orig<typeof import('../../lib/api')>()
  return {
    ...real,
    getTaskWorkerDetail: (...a: unknown[]) => getTaskWorkerDetail(...a),
    stopTaskWorker: vi.fn(async () => ({ ok: true })),
  }
})
import { ApiError } from '../../lib/api'
import { WorkerPanel } from './WorkerPanel'
import { WorkerDetail, fmtDuration } from './WorkerDetail'

const NOW = 1_800_000_000
function item(id: string, status: TaskWorkerItem['status'], extra: Partial<TaskWorkerItem> = {}): TaskWorkerItem {
  return { id, kind: 'job', name: id.split(':')[1] ?? id, status, started_at: NOW - 600, last_activity_at: NOW - 5,
    last_line: null, cost_usd: null, device: null, tab: null, stoppable: status === 'running', ...extra }
}
function list(items: TaskWorkerItem[], now = NOW): TaskWorkers {
  return { task_number: 7, scan_failed: false, workers: [], inflight: false, items, now }
}
function detail(it: TaskWorkerItem, extra: Partial<TaskWorkerDetail> = {}): TaskWorkerDetail {
  return { task_number: 7, item: it, duration_secs: 300, exit: null, command: null, script: null, brief: null,
    progress: null, liveness: null, log: [], log_empty_hint: false, result: null, files: [], ship: null, pane: null,
    ...extra }
}

afterEach(() => { getTaskWorkerDetail.mockReset() })

describe('drill-in inside the panel', () => {
  it('a tile is a button: opening shows the detail, Back returns and focuses the tile', async () => {
    const run = item('job:crawl', 'running')
    getTaskWorkerDetail.mockResolvedValue(detail(run, { log: ['page 1 ok'] }))
    render(<WorkerPanel taskNumber={7} data={list([run])} onClose={() => {}} />)
    const open = screen.getByTestId('worker-tile-job:crawl').querySelector('[data-testid="worker-open"]') as HTMLButtonElement
    expect(open.tagName).toBe('BUTTON')
    fireEvent.click(open)
    await screen.findByTestId('worker-detail')
    expect(screen.queryByTestId('worker-live')).toBeNull()
    expect(getTaskWorkerDetail).toHaveBeenCalledWith(7, 'job:crawl')
    expect(document.activeElement).toBe(screen.getByTestId('worker-detail-back'))
    fireEvent.click(screen.getByTestId('worker-detail-back'))
    await waitFor(() => expect(screen.getByTestId('worker-live')).toBeTruthy())
    await waitFor(() => expect(document.activeElement?.getAttribute('data-testid')).toBe('worker-open'))
    expect(document.activeElement?.closest('[data-testid="worker-tile-job:crawl"]')).not.toBeNull()
  })

  it('Escape in the detail goes back to the list; a second Escape closes the panel', async () => {
    const done = item('job:old', 'done')
    getTaskWorkerDetail.mockResolvedValue(detail(done))
    const onClose = vi.fn()
    render(<WorkerPanel taskNumber={7} data={list([done])} onClose={onClose} />)
    fireEvent.click(screen.getByTestId('worker-finished-toggle'))
    fireEvent.click(screen.getByTestId('worker-tile-job:old').querySelector('[data-testid="worker-open"]')!)
    await screen.findByTestId('worker-detail')
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(onClose).not.toHaveBeenCalled()
    await waitFor(() => expect(screen.queryByTestId('worker-detail')).toBeNull())
    await waitFor(() => expect(document.activeElement?.closest('[data-testid="worker-tile-job:old"]')).not.toBeNull())
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('a live worker re-fetches on each panel poll; a finished one does not', async () => {
    const run = item('job:live', 'running')
    getTaskWorkerDetail.mockResolvedValue(detail(run))
    const { rerender } = render(<WorkerDetail taskNumber={7} workerId="job:live" fallback={run} tick={1} onBack={() => {}} />)
    await waitFor(() => expect(getTaskWorkerDetail).toHaveBeenCalledTimes(1))
    rerender(<WorkerDetail taskNumber={7} workerId="job:live" fallback={run} tick={2} onBack={() => {}} />)
    await waitFor(() => expect(getTaskWorkerDetail).toHaveBeenCalledTimes(2))

    getTaskWorkerDetail.mockReset()
    const fin = item('job:fin', 'done')
    getTaskWorkerDetail.mockResolvedValue(detail(fin))
    const r2 = render(<WorkerDetail taskNumber={7} workerId="job:fin" fallback={fin} tick={1} onBack={() => {}} />)
    await screen.findAllByTestId('detail-status')
    await act(async () => { r2.rerender(<WorkerDetail taskNumber={7} workerId="job:fin" fallback={fin} tick={2} onBack={() => {}} />) })
    expect(getTaskWorkerDetail).toHaveBeenCalledTimes(1)
  })

  it('a 404 says the worker is no longer listed', async () => {
    getTaskWorkerDetail.mockRejectedValue(new ApiError(404, 'not found'))
    render(<WorkerDetail taskNumber={7} workerId="job:x" fallback={null} tick={1} onBack={() => {}} />)
    expect(await screen.findByTestId('worker-detail-gone')).toBeTruthy()
  })
})

describe('sections', () => {
  it('header, brief collapsed, progress, empty-log hint and Stop for a running claude -p job', async () => {
    const run = item('job:brief', 'running', { cost_usd: null })
    getTaskWorkerDetail.mockResolvedValue(detail(run, {
      command: 'bash go.sh',
      brief: { name: 'BRIEF.md', lines: ['# Do the thing', 'step one'], truncated: true },
      progress: { headline: 'Halfway', done: false, updated: NOW,
        stages: [{ label: 'Build', state: 'done', note: null }, { label: 'Lanes', state: 'running', note: '2 left', done: 3, total: 5 }] },
      liveness: { state: 'running', alive: true, running_secs: 600, last_activity_secs: 5 },
      log_empty_hint: true,
    }))
    render(<WorkerDetail taskNumber={7} workerId="job:brief" fallback={run} tick={1} onBack={() => {}} />)
    await screen.findByTestId('detail-asked')
    expect(screen.getByTestId('detail-command').textContent).toBe('bash go.sh')
    const brief = screen.getByTestId('detail-brief')
    expect(brief.textContent).toContain('first 2 lines')
    expect(brief.textContent).not.toContain('step one')       // collapsed by default
    fireEvent.click(brief.querySelector('button')!)
    expect(brief.textContent).toContain('step one')
    expect(screen.getAllByTestId('detail-stage').map(s => s.textContent)).toEqual(['Builddone', 'Lanes3/52 left'])
    expect(screen.getByTestId('detail-liveness').textContent).toContain('Job alive')
    expect(screen.getByTestId('detail-log-empty').textContent).toContain('Empty until it ends')
    expect(screen.getByTestId('worker-detail-header').querySelector('[data-testid="worker-stop"]')).not.toBeNull()
  })

  it('a named image file that cannot load says "Image unavailable: <name>"', async () => {
    const fin = item('job:img', 'done', { finished_at: NOW - 60 })
    getTaskWorkerDetail.mockResolvedValue(detail(fin, {
      files: [{ name: 'gone.png', url: '/api/tasks/7/attachments/gone.png', image: true, mtime: NOW }],
    }))
    render(<WorkerDetail taskNumber={7} workerId="job:img" fallback={fin} tick={1} onBack={() => {}} />)
    const files = await screen.findByTestId('detail-files')
    const { _setImageProbe } = await import('../AttachmentImage')
    _setImageProbe(async () => 'missing')
    fireEvent.error(files.querySelector('img') as HTMLImageElement)
    await waitFor(() => expect(files.querySelector('[data-testid="image-unavailable"]')?.textContent).toBe('Image unavailable: gone.png'))
  })

  it('a finished job: exit code, cost with its note, result markdown, files, log; no Stop', async () => {
    const fin = item('job:sum', 'done', { finished_at: NOW - 60, cost_usd: 1.5, cost_lower_bound: true, cost_note: 'A lower bound.' })
    getTaskWorkerDetail.mockResolvedValue(detail(fin, {
      exit: 0,
      log: ['read 14 tickets', 'wrote RESULT_S.md'],
      result: { name: 'RESULT_S.md', markdown: '# Summary\n\n**14** tickets' },
      files: [{ name: 'chart.png', url: '/api/tasks/7/attachments/chart.png', image: true, mtime: NOW },
        { name: 'rows.csv', url: '/api/tasks/7/attachments/rows.csv', image: false, mtime: NOW }],
    }))
    render(<WorkerDetail taskNumber={7} workerId="job:sum" fallback={fin} tick={1} onBack={() => {}} />)
    await screen.findByTestId('detail-result')
    expect(screen.getByTestId('detail-exit').textContent).toBe('0')
    expect(screen.getByTestId('detail-cost').textContent).toContain('≥ $1.50')
    expect(screen.getByTestId('detail-cost').textContent).toContain('A lower bound.')
    expect(screen.getByTestId('detail-result').querySelector('strong')?.textContent).toBe('14')
    const hrefs = Array.from(screen.getByTestId('detail-files').querySelectorAll('a')).map(a => a.getAttribute('href'))
    expect(hrefs).toEqual(['/api/tasks/7/attachments/chart.png', '/api/tasks/7/attachments/rows.csv'])
    expect(screen.getByTestId('detail-files').querySelector('img')?.getAttribute('src')).toBe('/api/tasks/7/attachments/chart.png')
    expect(screen.getByTestId('detail-log-lines').textContent).toBe('read 14 tickets\nwrote RESULT_S.md')
    expect(screen.queryByTestId('worker-stop')).toBeNull()
  })

  it('a refused promotion check shows the reason, branch and that its card was posted', async () => {
    const chk = item('job:chk', 'failed')
    getTaskWorkerDetail.mockResolvedValue(detail(chk, {
      exit: 3,
      ship: { kind: 'check', branch: 'selfmod/sample-2026-12-15', sha: 'abcdef1234567', outcome: 'refused',
        reason: '1 test fails on this branch', card: { task: 7 }, summary: 'Refused: 1 test fails on this branch' },
    }))
    render(<WorkerDetail taskNumber={7} workerId="job:chk" fallback={chk} tick={1} onBack={() => {}} />)
    const ship = await screen.findByTestId('detail-ship')
    expect(ship.textContent).toContain('Promotion check')
    expect(screen.getByTestId('detail-ship-outcome').textContent).toBe('Refused')
    expect(screen.getByTestId('detail-ship-outcome').className).toContain('text-on-red')
    expect(screen.getByTestId('detail-ship-reason').textContent).toBe('1 test fails on this branch')
    expect(ship.textContent).toContain('selfmod/sample-2026-12-15')
    expect(screen.getByTestId('detail-ship-card').textContent).toContain('this thread')
    expect(screen.getByTestId('detail-exit').className).toContain('text-red')
  })

  it('a shipped promotion reads Shipped <sha7>', async () => {
    const p = item('job:p', 'done')
    getTaskWorkerDetail.mockResolvedValue(detail(p, {
      ship: { kind: 'promote', branch: 'selfmod/x', sha: '1234567abcdef', outcome: 'shipped', reason: null, card: null, summary: 'Shipped 1234567' },
    }))
    render(<WorkerDetail taskNumber={7} workerId="job:p" fallback={p} tick={1} onBack={() => {}} />)
    expect((await screen.findByTestId('detail-ship-outcome')).textContent).toBe('Shipped 1234567')
  })

  it('a browser run shows device, site and goal, and no log section', async () => {
    const pane = item('pane:r1', 'running', { kind: 'pane', device: 'Test Laptop', tab: 'portal.example.com', stoppable: true })
    getTaskWorkerDetail.mockResolvedValue(detail(pane, {
      pane: { goal: 'sign in to the sample portal', device: 'Test Laptop', site: 'portal.example.com', summary: null },
    }))
    render(<WorkerDetail taskNumber={7} workerId="pane:r1" fallback={pane} tick={1} onBack={() => {}} />)
    const sec = await screen.findByTestId('detail-pane')
    expect(sec.textContent).toContain('Test Laptop')
    expect(sec.textContent).toContain('portal.example.com')
    expect(screen.queryByTestId('detail-log')).toBeNull()
    expect(screen.getByText('Browser run', { selector: 'span' })).toBeTruthy()
  })
})

describe('fmtDuration', () => {
  it('formats seconds, minutes and hours', () => {
    expect(fmtDuration(42)).toBe('42s')
    expect(fmtDuration(125)).toBe('2m 5s')
    expect(fmtDuration(3 * 3600 + 120)).toBe('3h 2m')
    expect(fmtDuration(null)).toBeNull()
  })
})
