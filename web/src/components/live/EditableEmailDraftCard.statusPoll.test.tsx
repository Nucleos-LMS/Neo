import { expect, it, vi, afterEach, beforeEach } from 'vitest'
import { render, screen, cleanup, act } from '@testing-library/react'

import { EditableEmailDraftCard } from './EditableEmailDraftCard'
import { getDraftStatus } from '../../lib/api'
import { POLL_TIMEOUT_MS } from '../../lib/poll'

// Exchange Online outage: /status hung 20-80 s per call while
// Graph returned 502/503/504, the 5 s interval kept firing regardless, and a
// single open card stacked six hung requests — every connection Safari has
// on HTTP/1.1. The message box then timed out against a server answering in
// 20 ms. The poll must never overlap itself, and each poll must give up.

vi.mock('../../lib/api', async importOriginal => {
  const orig = await importOriginal<typeof import('../../lib/api')>()
  return {
    ...orig,
    getDraftStatus: vi.fn(),
    getDraftAttachments: vi.fn(async () => ({ attachments: [] })),
    getMe: vi.fn(async () => ({ email: 'owner@example.com', name: 'Avery' })),
  }
})

const statusMock = vi.mocked(getDraftStatus)

type Deferred = { resolve: (v: Awaited<ReturnType<typeof getDraftStatus>>) => void; signal?: AbortSignal }
let pending: Deferred[] = []

beforeEach(() => {
  pending = []
  statusMock.mockReset()
  statusMock.mockImplementation((_t, _d, signal) =>
    new Promise(resolve => { pending.push({ resolve, signal }) }),
  )
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })))
  vi.useFakeTimers()
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

function mount() {
  render(
    <EditableEmailDraftCard
      taskNumber={3385}
      draftId="AAMkADAwMDAwMDAw-real-draft-id"
      meta={{ type: 'email', subject: 'OU policy grid', to: ['support@example.com'], body: 'Hi' } as never}
      onSend={async () => {}}
    />,
  )
}

it('never starts a second status poll while the first is still pending', async () => {
  mount()
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  expect(statusMock).toHaveBeenCalledTimes(1)
  await act(async () => { await vi.advanceTimersByTimeAsync(4_000) })
  await act(async () => { await vi.advanceTimersByTimeAsync(4_000) })
  expect(statusMock).toHaveBeenCalledTimes(1)
})

it('abandons a hung poll after the timeout and only then polls again', async () => {
  mount()
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  const first = pending[0]
  expect(first.signal?.aborted).toBe(false)
  await act(async () => { await vi.advanceTimersByTimeAsync(POLL_TIMEOUT_MS) })
  expect(first.signal?.aborted).toBe(true)
  // The abandoned promise never settles (a real fetch would reject on abort);
  // the guard must still clear so the next tick can run.
  await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
  expect(statusMock).toHaveBeenCalledTimes(2)
})

it('shows a muted delay line when the server is answering from memory', async () => {
  mount()
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  await act(async () => {
    pending[0].resolve({ sent: false, scheduled_at: null, degraded: 'microsoft' })
    await vi.advanceTimersByTimeAsync(0)
  })
  expect(screen.getByTestId('graph-degraded').textContent).toContain('Mail status delayed (Microsoft)')
  // A healthy answer clears it.
  await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
  expect(statusMock).toHaveBeenCalledTimes(2)
  await act(async () => {
    pending[1].resolve({ sent: false, scheduled_at: null })
    await vi.advanceTimersByTimeAsync(0)
  })
  expect(screen.queryByTestId('graph-degraded')).toBeNull()
})
