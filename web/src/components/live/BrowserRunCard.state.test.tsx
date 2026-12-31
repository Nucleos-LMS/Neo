import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { BrowserRunCard } from './BrowserRunCard'
import { PinDockButton, PinDockFrame } from './PinDock'
import { progressView } from './CardStateChip'
import { _resetRunStates, clockTime, type RunState } from '../../lib/runState'
import type { Pin } from '../../lib/api'

// A pinned browser card whose run had ended still read "Recorded" over a full
// scrub bar. The card and the pinned header now
// show the SERVER's verdict: LIVE · frame N · updated Ns ago / Finished HH:MM
// · m:ss replay / Recording stopped unexpectedly at HH:MM.

const NOW = Date.now()
const ENDED = NOW - 30 * 60_000
const MANIFEST = {
  run: 'auto-1', title: 'Remote browser: login.microsoftonline.com', live: true,
  started_at: ENDED - 385_000,
  frames: Array.from({ length: 92 }, (_, i) => ({ n: `bw_auto-1_${String(i + 1).padStart(5, '0')}.jpg`, t: ENDED - 385_000 + i * 4185 })),
  updated_at: ENDED,
}

let state: RunState | null = null
let stateStatus = 200
let statePending = false
let feed: Record<string, unknown> = {}

const h = vi.hoisted(() => ({ pins: [] as Pin[] }))
vi.mock('../../hooks/usePins', () => ({
  usePins: () => ({ pins: h.pins, pin: vi.fn(), unpin: vi.fn(), isPinned: () => false, refresh: vi.fn() }),
}))

beforeEach(() => {
  localStorage.clear()
  _resetRunStates()
  stateStatus = 200
  statePending = false
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const u = String(url)
    if (u.includes('/browser-runs/')) {
      if (statePending) return new Promise<Response>(() => {})
      if (stateStatus !== 200 || !state) return new Response('{}', { status: stateStatus === 200 ? 404 : stateStatus })
      return new Response(JSON.stringify(state), { status: 200 })
    }
    if (u.includes('/job-liveness')) return new Response('{}', { status: 404 })
    if (u.includes('feed.json')) return new Response(JSON.stringify(feed), { status: 200 })
    if (u.includes('bw_auto-1.json')) return new Response(JSON.stringify(MANIFEST), { status: 200 })
    return new Response('', { status: 404 })
  }))
})

afterEach(() => {
  cleanup()
  _resetRunStates()
  vi.unstubAllGlobals()
  localStorage.clear()
})

const META = { type: 'browser', run: 'auto-1', manifest: 'bw_auto-1.json', title: 'Remote browser' }

it('LIVE: red pulsing chip and "LIVE · frame N · updated Ns ago" from the server', async () => {
  state = { run: 'auto-1', state: 'live', frames: 92, age_secs: 3, recorder_alive: true }
  render(<BrowserRunCard taskNumber={3936} meta={META} />)
  await waitFor(() => expect(screen.getByTestId('run-state').textContent).toMatch(/^LIVE · frame 92 · updated \d+s ago/))
  const chip = screen.getByTestId('run-chip')
  expect(chip.textContent).toBe('Live')
  expect(chip.dataset.tone).toBe('live')
  expect(chip.querySelector('.animate-ping')).not.toBeNull()
})

it('FINISHED: grey "Finished <viewer time> · m:ss replay" — never "Recorded"', async () => {
  // The manifest still says live:true (a recorder that was mid-write); the
  // server's verdict wins.
  state = { run: 'auto-1', state: 'finished', outcome: 'done', frames: 92, ended_at: ENDED, duration_ms: 385_000 }
  render(<BrowserRunCard taskNumber={3936} meta={META} />)
  await waitFor(() =>
    expect(screen.getByTestId('run-state').textContent).toContain(`Finished ${clockTime(ENDED)} · 6:25 replay`))
  const chip = screen.getByTestId('run-chip')
  expect(chip.textContent).toBe(`Finished ${clockTime(ENDED)}`)
  expect(chip.dataset.tone).toBe('done')
  expect(chip.querySelector('.animate-ping')).toBeNull()
  expect(screen.queryByText(/Recorded/)).toBeNull()
  expect(screen.queryByText(/^Live$/)).toBeNull()
})

it('DIED: red "Recording stopped unexpectedly at HH:MM"', async () => {
  state = { run: 'auto-1', state: 'died', frames: 92, ended_at: ENDED, recorder_alive: false }
  render(<BrowserRunCard taskNumber={3936} meta={META} />)
  await waitFor(() =>
    expect(screen.getByTestId('run-state').textContent).toContain(
      `Recording stopped unexpectedly at ${clockTime(ENDED)}`))
  const chip = screen.getByTestId('run-chip')
  expect(chip.dataset.tone).toBe('dead')
  expect(chip.textContent).toBe(`Stopped ${clockTime(ENDED)}`)
})

it('an older server with no state route falls back to the manifest, not "Recorded"', async () => {
  state = null
  stateStatus = 404
  render(<BrowserRunCard taskNumber={3936} meta={META} />)
  // live:true but 30 minutes without a write: unverifiable, says so with a time.
  await waitFor(() =>
    expect(screen.getByTestId('run-state').textContent).toContain(`No update since ${clockTime(ENDED)}`))
  expect(screen.queryByText(/Recorded/)).toBeNull()
})

it('before the server answers, the card does not guess a state from the manifest', async () => {
  state = null
  statePending = true
  render(<BrowserRunCard taskNumber={3936} meta={META} />)
  // The manifest (live:true, 30 min old) has loaded: the title is up...
  await waitFor(() => expect(screen.getByText('Remote browser: login.microsoftonline.com')).toBeDefined())
  // ...but no verdict is drawn from it while the server's is pending.
  expect(screen.queryByTestId('run-chip')).toBeNull()
  expect(screen.getByTestId('run-state').textContent).not.toMatch(/No update|Finished|LIVE/)
})

// -- the pinned dock -------------------------------------------------------------

function renderThread() {
  return render(
    <MemoryRouter initialEntries={['/tasks/3936']}>
      <PinDockFrame>
        <Routes>
          <Route path="/tasks/:taskNumber" element={<PinDockButton taskNumber={3936} />} />
        </Routes>
      </PinDockFrame>
    </MemoryRouter>,
  )
}

function pin(card_id: string, title: string, draft_meta: Record<string, unknown>): Pin {
  return {
    task: 3936, card_id, pinned_at: 1, url: '/app/tasks/3936', available: true, title,
    message: { kind: 'draft', draft_id: card_id, draft_meta } as unknown as Pin['message'],
  }
}

it('PINNED: each card header shows the state chip (browser Finished, progress silent)', async () => {
  state = { run: 'auto-1', state: 'finished', outcome: 'done', frames: 92, ended_at: ENDED, duration_ms: 385_000 }
  feed = { updated: Math.floor((NOW - 12 * 60_000) / 1000), done: false, stages: [{ label: 'x' }] }
  h.pins = [
    pin('browser-auto-1', 'Sign-in run', META),
    pin('progress-1', 'Login job', { type: 'progress', file: 'feed.json', title: 'Login job' }),
  ]
  renderThread()
  fireEvent.click(screen.getByRole('button', { name: /Pinned cards in this thread/ }))
  await waitFor(() => expect(screen.getAllByTestId('pin-state')).toHaveLength(2))
  const [b, p] = screen.getAllByTestId('pin-state')
  expect(b.textContent).toBe(`Finished ${clockTime(ENDED)}`)
  expect(p.textContent).toBe('No update for 12 min')
  expect(p.dataset.tone).toBe('idle')
})

it('PINNED: a died run reads Stopped in the header, a live one Live', async () => {
  state = { run: 'auto-1', state: 'died', frames: 92, ended_at: ENDED }
  h.pins = [pin('browser-auto-1', 'Sign-in run', META)]
  renderThread()
  fireEvent.click(screen.getByRole('button', { name: /Pinned cards in this thread/ }))
  await waitFor(() => expect(screen.getByTestId('pin-state').textContent).toBe(`Stopped ${clockTime(ENDED)}`))
})

it('progress chip: server job liveness beats the feed; done feed reads Finished', () => {
  const at = NOW - 20 * 60_000
  expect(progressView({ done: false }, { state: 'stopped', exit: 1 }, at, NOW)?.short).toBe('Stopped')
  expect(progressView({ done: false }, { state: 'running' }, at, NOW)?.short).toBe('Live')
  expect(progressView({ done: false }, { state: 'hung' }, at, NOW)?.tone).toBe('idle')
  expect(progressView({ done: true }, null, at, NOW)?.short).toBe(`Finished ${clockTime(at)}`)
  expect(progressView({ done: false }, null, at, NOW)?.short).toBe('No update for 20 min')
  expect(progressView({ done: false }, null, NOW - 60_000, NOW)?.short).toBe('Updated 1m ago')
})
