/* Avery, on iPhone: in the popped-open task sheet the
 * Workers and Browser header buttons "did nothing" — what they open paints
 * UNDER the sheet. In the sheet they now expand to /tasks/N?open=<action>,
 * and the full page runs the same tap once and strips the param. */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { PaneBadge, TaskWorkers } from './api'

const getTaskWorkers = vi.fn()
let badge: PaneBadge = { session: false }
const getPaneBadge = vi.fn(async () => badge)
vi.mock('./api', async orig => ({
  ...(await orig<typeof import('./api')>()),
  getTaskWorkers: (...a: unknown[]) => getTaskWorkers(...a),
  getPaneBadge: (...a: unknown[]) => getPaneBadge(...(a as [])),
}))
vi.mock('../hooks/usePins', () => ({
  usePins: () => ({ pins: [{ id: 'p1', task: 7 }], pin: vi.fn(), unpin: vi.fn(), isPinned: () => false, refresh: vi.fn() }),
  pinBrowserPane: vi.fn(async () => undefined),
}))

// TaskPanel hosts the real TaskChatPage; here a stub that exposes the hook.
let lastExpand: ((a: import('./headerExpand').HeaderAction) => void) | undefined
vi.mock('../pages/TaskChatPage', () => ({
  TaskChatPage: ({ onExpandAndRun }: { onExpandAndRun?: (a: import('./headerExpand').HeaderAction) => void }) => {
    lastExpand = onExpandAndRun
    return <div data-testid="thread" />
  },
}))

import { expandUrl, parseHeaderAction, useHeaderAutoRun, type HeaderAction } from './headerExpand'
import { WorkerHeaderButton } from '../components/workers/WorkerPanel'
import { BrowserHeaderButton } from '../components/live/BrowserHeaderButton'
import { PinDockButton } from '../components/live/PinDock'
import { TaskPanel } from '../components/TaskPanel'
import { DOCK_OPEN_EVENT } from './cardDock'
import { FRESH_PANE_URL, closeBrowserPane, getBrowserPane } from './browserPane'

const workers: TaskWorkers = { task_number: 7, scan_failed: false, workers: [], inflight: false, items: [], now: 1 }

beforeEach(() => {
  getTaskWorkers.mockResolvedValue(workers)
  getPaneBadge.mockClear()
  closeBrowserPane()
})
afterEach(() => closeBrowserPane())

describe('parse + url', () => {
  it('accepts only the known actions', () => {
    expect(parseHeaderAction('workers')).toBe('workers')
    expect(parseHeaderAction('browser')).toBe('browser')
    expect(parseHeaderAction('pins')).toBe('pins')
    expect(parseHeaderAction('rm -rf')).toBeNull()
    expect(parseHeaderAction(null)).toBeNull()
    expect(expandUrl(7, 'workers')).toBe('/tasks/7?open=workers')
  })
})

describe('in the sheet (expand set) a tap expands instead of acting behind the sheet', () => {
  it('workers: calls expand, opens no panel', async () => {
    const expand = vi.fn()
    render(<WorkerHeaderButton taskNumber={7} expand={expand} />)
    await waitFor(() => expect(getTaskWorkers).toHaveBeenCalled())
    fireEvent.click(screen.getByRole('button', { name: /Workers/ }))
    expect(expand).toHaveBeenCalledWith('workers')
    expect(screen.queryByTestId('worker-panel')).toBeNull()
  })
  it('browser: calls expand, opens no pane', async () => {
    const expand = vi.fn()
    render(<BrowserHeaderButton taskNumber={7} expand={expand} />)
    fireEvent.click(screen.getByRole('button', { name: 'Open browser' }))
    expect(expand).toHaveBeenCalledWith('browser')
    expect(getBrowserPane()).toBeNull()
  })
  it('pins: calls expand, does not toggle the dock', () => {
    const expand = vi.fn()
    const seen = vi.fn()
    window.addEventListener('echo:pin-dock-toggle', seen)
    render(<PinDockButton taskNumber={7} expand={expand} />)
    fireEvent.click(screen.getByRole('button', { name: /Pinned cards/ }))
    expect(expand).toHaveBeenCalledWith('pins')
    expect(seen).not.toHaveBeenCalled()
    window.removeEventListener('echo:pin-dock-toggle', seen)
  })
  it('without expand (full page) the buttons still act in place', async () => {
    render(<WorkerHeaderButton taskNumber={7} />)
    await waitFor(() => expect(getTaskWorkers).toHaveBeenCalled())
    fireEvent.click(screen.getByRole('button', { name: /Workers/ }))
    expect(await screen.findByTestId('worker-panel')).toBeTruthy()
  })
})

describe('on arrival (autoRun) the full page runs the same tap once', () => {
  it('workers opens the panel and reports done', async () => {
    const done = vi.fn()
    render(<WorkerHeaderButton taskNumber={7} autoRun="workers" onAutoRan={done} />)
    expect(await screen.findByTestId('worker-panel')).toBeTruthy()
    expect(done).toHaveBeenCalledTimes(1)
  })
  it('workers ignores another action', async () => {
    render(<WorkerHeaderButton taskNumber={7} autoRun="browser" />)
    await waitFor(() => expect(getTaskWorkers).toHaveBeenCalled())
    expect(screen.queryByTestId('worker-panel')).toBeNull()
  })
  it('browser asks the server first, then opens a fresh pane when idle', async () => {
    badge = { session: false }
    const done = vi.fn()
    render(<BrowserHeaderButton taskNumber={7} autoRun="browser" onAutoRan={done} />)
    await waitFor(() => expect(done).toHaveBeenCalledTimes(1))
    expect(getBrowserPane()?.task).toBe(7)
    expect(getBrowserPane()?.url).toBe(FRESH_PANE_URL)
  })
  it('browser attaches to an existing session (takeover), not a fresh one', async () => {
    badge = { session: true, state: 'needs_you', url: 'https://accounts.google.com/x' } as PaneBadge
    const done = vi.fn()
    render(<BrowserHeaderButton taskNumber={7} autoRun="browser" onAutoRan={done} />)
    await waitFor(() => expect(done).toHaveBeenCalled())
    expect(getBrowserPane()?.url).toBe('https://accounts.google.com/x')
  })
  it('pins OPENS the dock (never a toggle)', () => {
    const opened = vi.fn()
    window.addEventListener(DOCK_OPEN_EVENT, opened)
    render(<PinDockButton taskNumber={7} autoRun="pins" />)
    expect(opened).toHaveBeenCalledTimes(1)
    window.removeEventListener(DOCK_OPEN_EVENT, opened)
  })
})

function Probe({ embedded = false }: { embedded?: boolean }) {
  const [a, clear] = useHeaderAutoRun(embedded)
  const loc = useLocation()
  return (
    <div>
      <span data-testid="action">{a ?? 'none'}</span>
      <span data-testid="search">{loc.search}</span>
      <button onClick={clear}>clear</button>
    </div>
  )
}

describe('useHeaderAutoRun', () => {
  const at = (url: string, embedded = false) =>
    render(
      <MemoryRouter initialEntries={[url]}>
        <Routes><Route path="/tasks/:n" element={<Probe embedded={embedded} />} /></Routes>
      </MemoryRouter>,
    )
  it('reads ?open= once and strips it, keeping other params', async () => {
    at('/tasks/7?open=workers&x=1')
    await waitFor(() => expect(screen.getByTestId('search').textContent).toBe('?x=1'))
    expect(screen.getByTestId('action').textContent).toBe('workers')
    fireEvent.click(screen.getByText('clear'))
    expect(screen.getByTestId('action').textContent).toBe('none')
  })
  it('strips an unknown action without running anything', async () => {
    at('/tasks/7?open=bogus')
    expect(screen.getByTestId('action').textContent).toBe('none')
    await waitFor(() => expect(screen.getByTestId('search').textContent).toBe(''))
  })
  it('is inert in the embedded sheet', () => {
    at('/tasks/7?open=workers', true)
    expect(screen.getByTestId('action').textContent).toBe('none')
    expect(screen.getByTestId('search').textContent).toBe('?open=workers')
  })
})

describe('TaskPanel wires the sheet to expand-then-act', () => {
  it('closes the panel and navigates to /tasks/N?open=<action>', async () => {
    const onClose = vi.fn()
    let path = ''
    function Where() {
      const l = useLocation()
      path = l.pathname + l.search
      return null
    }
    render(
      <MemoryRouter initialEntries={['/']}>
        <Where />
        <TaskPanel taskNumber={7} onClose={onClose} />
      </MemoryRouter>,
    )
    expect(lastExpand).toBeTypeOf('function')
    act(() => lastExpand!('workers' as HeaderAction))
    expect(onClose).toHaveBeenCalled()
    expect(path).toBe('/tasks/7?open=workers')
  })
})
