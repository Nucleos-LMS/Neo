/* Model chip, heartbeat background and live stream (model).
 * The chip says what the server could prove, never a guess: a transcript
 * model reads as its name, a --model flag reads "Requested: X", no model
 * renders nothing. The heartbeat breaks on unwatched (null) minutes. */
import { render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { TaskWorkerDetail, TaskWorkerItem, TaskWorkerModel } from '../../lib/api'

const getTaskWorkerDetail = vi.fn()
vi.mock('../../lib/api', async (orig) => {
  const real = await orig<typeof import('../../lib/api')>()
  return { ...real, getTaskWorkerDetail: (...a: unknown[]) => getTaskWorkerDetail(...a), stopTaskWorker: vi.fn(async () => ({ ok: true })) }
})
import { modelChipText, modelTitle, heartbeatPath, heartbeatSummary, heartbeatEvents, HEARTBEAT_MIN_EVENTS } from './model'
import { ModelChip, HeartbeatStrip } from './WorkerActivity'
import { WorkerPanel } from './WorkerPanel'
import { WorkerDetail } from './WorkerDetail'

const NOW = 1_800_000_000
const M = (ids: string[], labels: string[], requested = false): TaskWorkerModel =>
  ({ ids, labels, label: labels[0], requested, source: requested ? 'requested' : 'transcript' })
function item(id: string, status: TaskWorkerItem['status'], extra: Partial<TaskWorkerItem> = {}): TaskWorkerItem {
  return { id, kind: 'job', name: id.split(':')[1] ?? id, status, started_at: NOW - 600, last_activity_at: NOW - 5,
    last_line: 'working', cost_usd: null, device: null, tab: null, stoppable: status === 'running', ...extra }
}
function detail(it: TaskWorkerItem, extra: Partial<TaskWorkerDetail> = {}): TaskWorkerDetail {
  return { task_number: 7, item: it, duration_secs: 300, exit: null, command: null, script: null, brief: null,
    progress: null, liveness: null, log: [], log_empty_hint: false, result: null, files: [], ship: null, pane: null, ...extra }
}
afterEach(() => getTaskWorkerDetail.mockReset())

describe('model chip text', () => {
  it('a transcript model reads as its name; several add +N; a flag reads Requested; none is null', () => {
    expect(modelChipText(M(['claude-opus-5-5'], ['Opus 5.5']))).toBe('Opus 5.5')
    expect(modelChipText(M(['claude-sonnet-5-5', 'claude-haiku-5-5'], ['Sonnet 5.5', 'Haiku 5.5']))).toBe('Sonnet 5.5 +1')
    expect(modelChipText(M(['opus'], ['opus'], true))).toBe('Requested: opus')
    expect(modelChipText(null)).toBeNull()
    expect(modelChipText(undefined)).toBeNull()
  })
  it('the tooltip carries every exact id', () => {
    const t = modelTitle(M(['claude-sonnet-5-5', 'claude-haiku-5-5'], ['Sonnet 5.5', 'Haiku 5.5']))
    expect(t).toContain('claude-sonnet-5-5')
    expect(t).toContain('claude-haiku-5-5')
  })
  it('the chip renders nothing without a model and never uses text-white', () => {
    const { container } = render(<ModelChip model={null} />)
    expect(container.textContent).toBe('')
    render(<ModelChip model={M(['claude-opus-5-5'], ['Opus 5.5'])} />)
    const chip = screen.getByTestId('tile-model')
    expect(chip.textContent).toBe('Opus 5.5')
    expect(chip.getAttribute('title')).toContain('claude-opus-5-5')
    expect(chip.className).not.toMatch(/\btext-white\b/)
    expect(chip.getAttribute('data-requested')).toBe('false')
  })
})

describe('heartbeat', () => {
  it('a null bucket breaks the line into two areas; all-null or no data draws nothing', () => {
    const p = heartbeatPath({ start: 0, step: 60, counts: [1, 2, null, 3, 4] })
    expect((p.match(/M/g) ?? []).length).toBe(2)
    expect(heartbeatPath({ start: 0, step: 60, counts: [null, null] })).toBe('')
    expect(heartbeatPath(null)).toBe('')
  })
  it('an idle run is flat at zero, not missing', () => {
    const p = heartbeatPath({ start: 0, step: 60, counts: [0, 0, 0] })
    expect(p).not.toBe('')
    expect(p).not.toMatch(/NaN/)
  })
  it('the summary counts real events, and says when nothing happened', () => {
    expect(heartbeatSummary({ start: 0, step: 60, counts: [1, null, 2, 0] })).toMatch(/^3 events/)
    expect(heartbeatSummary({ start: 0, step: 60, counts: [0, 0] })).toMatch(/No activity/)
    expect(heartbeatSummary(null)).toBeNull()
  })
  it('the tile strip is decorative, compact and full-width, never a background', () => {
    render(<HeartbeatStrip compact hb={{ start: 0, step: 60, counts: [1, 3, 2] }} tone="text-blue" />)
    const svg = screen.getByTestId('tile-heartbeat')
    expect(svg.getAttribute('aria-hidden')).toBe('true')
    const cls = svg.getAttribute('class') ?? ''
    expect(cls).toMatch(/\bw-full\b/)
    expect(cls).toMatch(/\bh-5\b/)
    expect(cls).not.toMatch(/\babsolute\b/)
    expect(cls).not.toMatch(/opacity-\[0\.1/)
  })
  it('the detail header draws its heartbeat as its own full-width row, and only from 3 events up', async () => {
    expect(HEARTBEAT_MIN_EVENTS).toBe(3)
    expect(heartbeatEvents({ start: 0, step: 60, counts: [null, 1, null, 1] })).toBe(2)
    const few = item('job:few', 'running', { heartbeat: { start: NOW - 1800, step: 60, counts: [null, null, 1, 1] } })
    getTaskWorkerDetail.mockResolvedValue(detail(few))
    const r1 = render(<WorkerDetail taskNumber={7} workerId="job:few" fallback={few} tick={1} onBack={() => {}} />)
    await screen.findByTestId('detail-activity')
    expect(screen.getByTestId('detail-activity').textContent).toMatch(/^2 events/)
    expect(screen.queryByTestId('detail-heartbeat')).toBeNull()
    expect(screen.queryByTestId('tile-heartbeat')).toBeNull()       // no background sliver either
    r1.unmount()
    const many = item('job:many', 'running', { heartbeat: { start: NOW - 1800, step: 60, counts: [null, 1, 1, 1] } })
    getTaskWorkerDetail.mockResolvedValue(detail(many))
    render(<WorkerDetail taskNumber={7} workerId="job:many" fallback={many} tick={1} onBack={() => {}} />)
    const svg = await screen.findByTestId('detail-heartbeat')
    expect(svg.getAttribute('aria-hidden')).toBe('true')
    expect(svg.getAttribute('class')).toMatch(/\bw-full\b/)
    expect(svg.getAttribute('class')).toMatch(/\bh-8\b/)
    expect(svg.getAttribute('class')).not.toMatch(/\babsolute\b/)
    // its own row: after the header rows, before the Stop row
    const header = screen.getByTestId('worker-detail-header')
    const kids = Array.from(header.children)
    const dl = header.querySelector('dl')!
    expect(kids.indexOf(svg as unknown as Element)).toBe(kids.indexOf(dl) + 1)
    expect(kids.indexOf(svg as unknown as Element)).toBeLessThan(kids.length - 1)
  })
})

describe('tile + detail', () => {
  it('a tile shows the chip and its heartbeat as a bottom strip from 3 events up; a bash job shows neither', () => {
    const a = item('job:claude', 'running', { model: M(['claude-opus-5-5'], ['Opus 5.5']), heartbeat: { start: NOW - 1800, step: 60, counts: [1, 2, 3] } })
    const b = item('job:bash', 'running', { model: null, heartbeat: null })
    const c = item('job:few', 'running', { heartbeat: { start: NOW - 1800, step: 60, counts: [null, null, 1] } })
    render(<WorkerPanel taskNumber={7} data={{ task_number: 7, scan_failed: false, workers: [], inflight: false, items: [a, b, c], now: NOW }} onClose={() => {}} />)
    const ta = screen.getByTestId('worker-tile-job:claude')
    expect(ta.querySelector('[data-testid="tile-model"]')?.textContent).toBe('Opus 5.5')
    const hb = ta.querySelector('[data-testid="tile-heartbeat"]')
    expect(hb).not.toBeNull()
    expect(ta.lastElementChild?.contains(hb!)).toBe(true) // its own row along the tile's bottom
    expect(hb!.getAttribute('class')).toMatch(/\bw-full\b/)
    const tb = screen.getByTestId('worker-tile-job:bash')
    expect(tb.querySelector('[data-testid="tile-model"]')).toBeNull()
    expect(tb.querySelector('[data-testid="tile-heartbeat"]')).toBeNull()
    // 1 event: no strip (the title still says the count)
    const tc = screen.getByTestId('worker-tile-job:few')
    expect(tc.querySelector('[data-testid="tile-heartbeat"]')).toBeNull()
    expect(tc.getAttribute('title')).toMatch(/^1 event/)
  })
  it('the detail lists every model with its exact id and shows the stream, tools marked', async () => {
    const run = item('job:c', 'running', { model: M(['claude-sonnet-5-5', 'claude-haiku-5-5'], ['Sonnet 5.5', 'Haiku 5.5']) })
    getTaskWorkerDetail.mockResolvedValue(detail(run, { model: run.model, stream_kind: 'transcript', stream: [
      { t: NOW - 20, kind: 'text', text: 'Reading the sitemap.' }, { t: NOW - 10, kind: 'tool', text: 'Bash: ls' }] }))
    render(<WorkerDetail taskNumber={7} workerId="job:c" fallback={run} tick={1} onBack={() => {}} />)
    const lines = await screen.findByTestId('detail-stream-lines')
    const m = screen.getByTestId('detail-model')
    expect(m.textContent).toContain('Sonnet 5.5')
    expect(m.textContent).toContain('Haiku 5.5')
    expect(m.querySelector('[title="claude-haiku-5-5"]')).not.toBeNull()
    const lis = lines.querySelectorAll('li')
    expect(lis.length).toBe(2)
    expect(lis[1].getAttribute('data-kind')).toBe('tool')     // newest at the bottom
    expect(lis[1].textContent).toBe('Bash: ls')
  })
  it('a running claude job with no tagged session says so', async () => {
    const run = item('job:u', 'running', { model: M(['opus'], ['opus'], true) })
    getTaskWorkerDetail.mockResolvedValue(detail(run, { model: run.model, stream_kind: 'none', stream: [] }))
    render(<WorkerDetail taskNumber={7} workerId="job:u" fallback={run} tick={1} onBack={() => {}} />)
    expect((await screen.findByTestId('detail-stream-empty')).textContent).toBe('No live stream recorded for this job.')
    expect(screen.getByTestId('detail-model').textContent).toContain('Requested: opus')
  })
  it('a bash job: the log is the stream, no separate stream section', async () => {
    const run = item('job:b', 'running')
    getTaskWorkerDetail.mockResolvedValue(detail(run, { stream_kind: 'log', stream: [], log: ['line 1'] }))
    render(<WorkerDetail taskNumber={7} workerId="job:b" fallback={run} tick={1} onBack={() => {}} />)
    const log = await screen.findByTestId('detail-log')
    expect(log.textContent).toContain('Live stream (its log)')
    expect(screen.queryByTestId('detail-stream')).toBeNull()
    expect(screen.queryByTestId('detail-model')).toBeNull()
  })
})
