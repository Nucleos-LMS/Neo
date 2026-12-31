import { describe, expect, it } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import type { NeoReleaseJob, NeoReleases } from '../../lib/api'
import {
  currentProblem, dayLabel, duration, jobLook, resolvedLine, stateWord, successLine, workingLine,
} from './releaseStatus'
import { ActiveJobBanner, ReleaseSummary, ReleaseTimeline } from './ReleaseTimeline'

const NOW = new Date('2026-11-20T22:13:00Z')

const oldFail: NeoReleaseJob = {
  id: 'cut-beta-20261120T072215Z-1064', action: 'cut-beta', state: 'failed', by: 'alex@example.org',
  sha: 'dddddddddddddddd', error: 'BUILD CHECK: 2 problem(s) in 1 file(s); refusing to build.',
  error_summary: 'Build check: 2 problems in 1 file', current: false, superseded: true,
  superseded_by: { job: 'cut-beta-20261120T220005Z-79044', version: '2026.11.20.2', finished_at: '2026-11-20T22:02:10Z' },
  created_at: '2026-11-20T07:22:15Z', started_at: '2026-11-20T07:23:01Z', finished_at: '2026-11-20T07:23:52Z', duration_s: 51,
}
const okCut: NeoReleaseJob = {
  id: 'cut-beta-20261120T220005Z-79044', action: 'cut-beta', state: 'done', current: true,
  sha: 'bbbbbbbbbbbbbbbb', result: { version: '2026.11.20.2', ok: true },
  created_at: '2026-11-20T22:00:05Z', started_at: '2026-11-20T22:01:01Z', finished_at: '2026-11-20T22:02:10Z', duration_s: 69,
}
const okPub: NeoReleaseJob = {
  id: 'publish-stable-20261120T220454Z-1', action: 'publish-stable', state: 'done', current: true,
  version: '2026.11.20.2', created_at: '2026-11-20T22:04:54Z', started_at: '2026-11-20T22:05:01Z',
  finished_at: '2026-11-20T22:05:02Z', duration_s: 1, by: 'alex@example.org',
}
const latestFail: NeoReleaseJob = { ...oldFail, id: 'cut-beta-x', current: true, superseded: false, superseded_by: null }

function rel(jobs: NeoReleaseJob[]): NeoReleases {
  return {
    gates: { publisher_enabled: true, signing_key_present: true, signing_key_label: 'k', ready: true },
    channels: {
      beta: { version: '2026.11.20.2', published_at: '2026-11-20T22:02:10Z' },
      stable: { version: '2026.11.20.2', published_at: '2026-11-20T22:05:02Z' },
    },
    history: { beta: [], stable: [] }, artifacts: [], jobs,
  } as unknown as NeoReleases
}

describe('job state mapping', () => {
  it('queued reads as Starting, running as Working, never bare "queued"', () => {
    expect(stateWord({ id: 'a', action: 'cut-beta', state: 'queued' })).toBe('Starting… (usually under a minute)')
    expect(stateWord({ id: 'a', action: 'cut-beta', state: 'running' })).toBe('Working…')
    expect(jobLook({ id: 'a', action: 'cut-beta', state: 'queued' })).toBe('working')
  })
  it('a superseded failure is resolved (grey), the newest failure is red', () => {
    expect(jobLook(oldFail)).toBe('resolved')
    expect(jobLook(latestFail)).toBe('failed')
    expect(jobLook({ ...latestFail, current: false })).toBe('retried')
    expect(currentProblem([okPub, okCut, oldFail])).toBeNull()
    expect(currentProblem([latestFail, okPub, okCut])?.id).toBe('cut-beta-x')
  })
  it('says publish vs build correctly', () => {
    expect(workingLine({ id: 'p', action: 'publish-stable', state: 'queued', version: '2026.11.20.2' }))
      .toBe('Publishing 2026.11.20.2 to stable…')
    expect(workingLine({ id: 'c', action: 'cut-beta', state: 'running', sha: 'bbbbbbbbbbbbbbbb' }))
      .toBe('Building bbbbbbbbbb…')
    expect(successLine(okPub)).toBe('Stable is now 2026.11.20.2')
    expect(successLine(okCut)).toBe('Beta 2026.11.20.2 built and published')
  })
  it('formats durations, days and the resolved line', () => {
    expect(duration(1)).toBe('took 1s')
    expect(duration(252)).toBe('took 4m 12s')
    expect(dayLabel(new Date(NOW.getTime() - 86400_000), NOW)).toBe('Yesterday')
    expect(resolvedLine(oldFail)).toMatch(/^Resolved - fixed by 2026\.11\.20\.2 on /)
  })
})

describe('ReleaseSummary', () => {
  it('is green when the only failure was superseded', () => {
    render(<ReleaseSummary rel={rel([okPub, okCut, oldFail])} now={NOW} />)
    const h = screen.getByTestId('release-health')
    expect(h.textContent).toContain('All good - no current problems')
    expect(screen.queryByRole('alert')).toBeNull()
    expect(screen.getAllByText('2026.11.20.2')).toHaveLength(2)
  })
  it('is red with time and short reason when the newest cut failed', () => {
    render(<ReleaseSummary rel={rel([latestFail, okPub])} now={NOW} />)
    const a = screen.getByRole('alert')
    expect(a.textContent).toContain('Last Cut beta failed')
    expect(a.textContent).toContain('Build check: 2 problems in 1 file')
  })
})

describe('ReleaseTimeline', () => {
  it('renders resolved failures grey with the fix, times and durations, no raw id headline', () => {
    const { container } = render(<ReleaseTimeline jobs={[okPub, okCut, oldFail]} now={NOW} />)
    expect(screen.getByText('Today')).toBeTruthy()
    const rows = container.querySelectorAll('li[data-look]')
    expect([...rows].map(r => r.getAttribute('data-look'))).toEqual(['done', 'done', 'resolved'])
    const failRow = rows[2] as HTMLElement
    expect(failRow.className).not.toMatch(/red/)
    expect(within(failRow).queryByText(/text-red/)).toBeNull()
    expect(failRow.innerHTML).not.toMatch(/text-red/)
    expect(failRow.textContent).toMatch(/Resolved - fixed by 2026\.11\.20\.2/)
    expect(failRow.textContent).toContain('took 51s')
    expect(failRow.textContent).not.toContain(oldFail.id) // id only behind Details / title
    expect((rows[0] as HTMLElement).textContent).toContain('took 1s')
    expect((rows[0] as HTMLElement).textContent).toMatch(/min ago/)
  })
  it('renders the current failure red', () => {
    const { container } = render(<ReleaseTimeline jobs={[latestFail]} now={NOW} />)
    const row = container.querySelector('li[data-look]') as HTMLElement
    expect(row.getAttribute('data-look')).toBe('failed')
    expect(row.innerHTML).toMatch(/text-red/)
  })
  it('shows a time on every row (no timestamp-less jobs)', () => {
    const { container } = render(<ReleaseTimeline jobs={[okPub, okCut, oldFail]} now={NOW} />)
    for (const r of container.querySelectorAll('li[data-look]')) {
      expect(r.textContent).not.toContain('time unknown')
      expect(r.textContent).toMatch(/\d:\d\d/)
    }
  })
  it('keeps older jobs behind Show older', () => {
    const many = Array.from({ length: 13 }, (_, i) => ({ ...okCut, id: `j${i}` }))
    render(<ReleaseTimeline jobs={many} now={NOW} />)
    expect(screen.getByText('Show older (3)')).toBeTruthy()
  })
})

describe('ActiveJobBanner', () => {
  it('shows working state for a queued publish', () => {
    render(<ActiveJobBanner j={{ id: 'p', action: 'publish-stable', state: 'queued', version: '2026.11.20.2' }} />)
    const s = screen.getByRole('status')
    expect(s.textContent).toContain('Publishing 2026.11.20.2 to stable…')
    expect(s.textContent).toContain('Starting…')
  })
})
