import { describe, it, expect, vi, afterEach } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ProgressCard, livenessLine, livenessUrl, type Liveness } from './ProgressCard'

/**
 * A stopped bar cannot tell a slow job from a dead one. The card now leads with what the SERVER says
 * about the job's process, not with the bar.
 */

const FEED = {
  updated: Math.floor(Date.now() / 1000),
  headline: 'Full run',
  job: 'fullrun-3936',
  watch: ['lanes/fullrun'],
  stages: [{ key: 'a', label: 'Stage A', done: 63, total: 100, state: 'running' }],
}

function mockFetch(feed: unknown, lv: Liveness | null, lvStatus = 200) {
  const calls: string[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      calls.push(url)
      if (url.includes('/job-liveness')) {
        return new Response(JSON.stringify(lv ?? { error: 'x' }), { status: lvStatus })
      }
      return new Response(JSON.stringify(feed), { status: 200 })
    }),
  )
  return calls
}

afterEach(() => vi.unstubAllGlobals())

function mount() {
  render(<ProgressCard meta={{ type: 'progress', title: 'Run', file: 'feed.json' } as never} taskNumber={3936} />)
}

describe('ProgressCard — job liveness line', () => {
  it('green: job alive, running time, last activity, and says bars move on milestones', async () => {
    const calls = mockFetch(FEED, { state: 'running', alive: true, running_secs: 47 * 60, last_activity_secs: 12 })
    mount()
    const line = await screen.findByTestId('job-liveness')
    expect(line.dataset.tone).toBe('green')
    expect(line.textContent).toContain('Job alive · running 47m · last activity 12s ago')
    expect(line.textContent).toContain('bars move on milestones')
    const lu = calls.find(c => c.includes('/job-liveness'))!
    expect(lu).toBe('/api/tasks/3936/job-liveness?job=fullrun-3936&watch=lanes%2Ffullrun')
  })

  it('amber: alive but no activity for 15+ min reads possibly hung', async () => {
    mockFetch(FEED, { state: 'hung', alive: true, running_secs: 8 * 3600, last_activity_secs: 22 * 60 })
    mount()
    const line = await screen.findByTestId('job-liveness')
    expect(line.dataset.tone).toBe('amber')
    expect(line.textContent).toContain('Possibly hung · no activity in 22m · running 8h')
  })

  it('red: process gone without done=true reads job stopped with the exit code', async () => {
    mockFetch(FEED, { state: 'stopped', alive: false, exit: 137, last_activity_secs: 8 * 3600 })
    mount()
    const line = await screen.findByTestId('job-liveness')
    expect(line.dataset.tone).toBe('red')
    expect(line.textContent).toContain('Job stopped (exit 137)')
  })

  it('a stopped job behind a feed that says done is not shown as a failure', async () => {
    mockFetch({ ...FEED, done: true }, { state: 'finished', alive: false, exit: 0 })
    mount()
    await waitFor(() => expect(screen.getByText('Full run')).toBeTruthy())
    await new Promise(r => setTimeout(r, 20))
    expect(screen.queryByTestId('job-liveness')).toBeNull()
  })

  it('no job/watch in the feed: no probe, no line', async () => {
    const calls = mockFetch({ ...FEED, job: undefined, watch: undefined }, null)
    mount()
    await waitFor(() => expect(screen.getByText('Full run')).toBeTruthy())
    expect(calls.some(c => c.includes('/job-liveness'))).toBe(false)
    expect(screen.queryByTestId('job-liveness')).toBeNull()
  })

  it('a refused/failed probe hides the line rather than guessing', async () => {
    mockFetch(FEED, null, 400)
    mount()
    await waitFor(() => expect(screen.getByText('Full run')).toBeTruthy())
    await new Promise(r => setTimeout(r, 20))
    expect(screen.queryByTestId('job-liveness')).toBeNull()
  })

  it('a probe that fails AFTER a good one drops the old line (no stale green)', async () => {
    let ok = true
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/job-liveness')) {
        return ok
          ? new Response(JSON.stringify({ state: 'running', running_secs: 60, last_activity_secs: 5 }), { status: 200 })
          : new Response('{}', { status: 500 })
      }
      return new Response(JSON.stringify(FEED), { status: 200 })
    }))
    mount()
    await screen.findByTestId('job-liveness')
    ok = false
    fireEvent.click(screen.getByText('Refresh'))
    await waitFor(() => expect(screen.queryByTestId('job-liveness')).toBeNull())
  })

  it('a slow feed writer does not libel a live, active job as STALLED', async () => {
    const stale = { ...FEED, updated: Math.floor(Date.now() / 1000) - 3600 }
    mockFetch(stale, { state: 'running', alive: true, running_secs: 7200, last_activity_secs: 3 })
    mount()
    await screen.findByTestId('job-liveness')
    expect(screen.queryByText(/Stalled/)).toBeNull()
  })

  it('without liveness the same stale feed still reads STALLED (old guard kept)', async () => {
    const stale = { ...FEED, job: undefined, watch: undefined, updated: Math.floor(Date.now() / 1000) - 3600 }
    mockFetch(stale, null)
    mount()
    await screen.findByText(/Stalled/)
  })
})

describe('livenessLine / livenessUrl', () => {
  it('killed with no exit code says so', () => {
    expect(livenessLine({ state: 'stopped', exit: null }, false)?.text).toContain('killed, no exit code')
  })
  it('a hung job is flagged even when the feed claims done', () => {
    expect(livenessLine({ state: 'hung', last_activity_secs: 1000 }, true)?.tone).toBe('amber')
  })
  it('no task or nothing to watch = no url', () => {
    expect(livenessUrl(undefined, 'j', [])).toBe('')
    expect(livenessUrl(1, '', [])).toBe('')
  })
})

describe('ProgressCard — fan-out', () => {
  it('a window focus does not refetch; visibilitychange still does', async () => {
    const calls = mockFetch(FEED, { state: 'running', alive: true })
    mount()
    await screen.findByTestId('job-liveness')
    const before = calls.length
    window.dispatchEvent(new Event('focus'))
    await new Promise(r => setTimeout(r, 20))
    expect(calls.length).toBe(before)
    document.dispatchEvent(new Event('visibilitychange'))
    await waitFor(() => expect(calls.length).toBeGreaterThan(before))
  })

  it('a done feed is never probed for liveness', async () => {
    const calls = mockFetch({ ...FEED, done: true }, { state: 'finished' })
    mount()
    await waitFor(() => expect(screen.getByText('Full run')).toBeTruthy())
    await new Promise(r => setTimeout(r, 20))
    expect(calls.some(c => c.includes('/job-liveness'))).toBe(false)
  })

  it('a feed whose stages all ended does not listen for visibility refreshes', async () => {
    const calls = mockFetch(
      { ...FEED, stages: [{ key: 'a', label: 'A', state: 'done' }, { key: 'b', label: 'B', state: 'failed' }] },
      { state: 'stopped', exit: 1 },
    )
    mount()
    await screen.findByTestId('job-liveness')
    // The line can show a moment before the old listener is taken down.
    await new Promise(r => setTimeout(r, 50))
    const before = calls.length
    document.dispatchEvent(new Event('visibilitychange'))
    await new Promise(r => setTimeout(r, 20))
    expect(calls.length).toBe(before)
  })

  it('waits for the card to come near the viewport before fetching', async () => {
    const calls = mockFetch(FEED, { state: 'running', alive: true })
    let fire: ((e: { isIntersecting: boolean }[]) => void) | null = null
    let margin = ''
    class IO {
      constructor(cb: (e: { isIntersecting: boolean }[]) => void, opts: { rootMargin?: string }) {
        fire = cb
        margin = opts?.rootMargin ?? ''
      }
      observe() {}
      disconnect() {}
    }
    vi.stubGlobal('IntersectionObserver', IO)
    vi.stubGlobal('__NEO_EAGER_NEAR_VIEWPORT__', false)
    mount()
    await new Promise(r => setTimeout(r, 20))
    expect(calls.length).toBe(0)
    expect(margin).toBe('600px 0px')
    ;(fire as unknown as (e: { isIntersecting: boolean }[]) => void)([{ isIntersecting: true }])
    await screen.findByTestId('job-liveness')
    expect(calls.some(c => c.includes('feed.json'))).toBe(true)
  })
})
