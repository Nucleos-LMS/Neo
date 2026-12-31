import { expect, it, vi, afterEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { PinDockFrame, PinDockButton } from './PinDock'
import { Pinnable } from './Pinnable'
import type { Pin } from '../../lib/api'

// Pinning is PER THREAD (the owner: "pinning a card should be
// per thread... it shouldn't show the pin ui on the task list"), and the ONE
// way into the dock is the pin button in the thread header (the owner:
// the floating mid-screen edge tab sat over task-list rows and
// read as a system-wide dock). These tests pin the visible consequences: no
// pin chrome outside a thread, a header button that counts only the open
// thread, the dock scoped to that thread's own pins, and a card pin button
// that does not exist at rest.

const PINS: Pin[] = [
  {
    task: 101,
    card_id: 'draft-a',
    pinned_at: 1762000000,
    url: '/app/tasks/101',
    available: false,
    title: 'Thread one-oh-one',
    message: null,
  },
  {
    task: 202,
    card_id: 'draft-b',
    pinned_at: 1762000001,
    url: '/app/tasks/202',
    available: false,
    title: 'Thread two-oh-two',
    message: null,
  },
]

vi.mock('../../hooks/usePins', () => ({
  usePins: () => ({
    pins: PINS,
    pin: vi.fn(),
    unpin: vi.fn(),
    isPinned: () => false,
    refresh: vi.fn(),
  }),
}))

afterEach(() => {
  localStorage.clear()
})

function renderAt(path: string, taskNumber?: number) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <PinDockFrame>
        <Routes>
          <Route path="/" element={<span>Task list page</span>} />
          <Route
            path="/tasks/:taskNumber"
            element={
              <div>
                {/* In the app this button lives in TaskHeader; rendering it on
                    the route stands in for that. */}
                {taskNumber != null && <PinDockButton taskNumber={taskNumber} />}
                <span>Thread page</span>
              </div>
            }
          />
        </Routes>
      </PinDockFrame>
    </MemoryRouter>,
  )
}

it('shows no pin chrome on the task list, even with pins stored', () => {
  renderAt('/')
  expect(screen.getByText('Task list page')).toBeDefined()
  expect(screen.queryByRole('button', { name: /pinned/i })).toBeNull()
  expect(screen.queryByRole('complementary')).toBeNull()
})

it('renders the header pin button counting only the open thread', () => {
  renderAt('/tasks/101', 101)
  const btn = screen.getByRole('button', { name: 'Pinned cards in this thread (1)' })
  expect(btn).toBeDefined()
  // The button lives in the header flow — never a floating fixed-position tab.
  expect(btn.className).not.toContain('fixed')
})

it('renders no pin button in a thread with nothing pinned', () => {
  renderAt('/tasks/303', 303)
  expect(screen.queryByRole('button', { name: /pinned/i })).toBeNull()
})

it("opens the dock from the header button, listing only the open thread's pins", () => {
  renderAt('/tasks/101', 101)
  fireEvent.click(screen.getByRole('button', { name: 'Pinned cards in this thread (1)' }))
  expect(screen.getByText('Pinned in this thread')).toBeDefined()
  expect(screen.getByText('Thread one-oh-one')).toBeDefined()
  expect(screen.queryByText('Thread two-oh-two')).toBeNull()
})

it('toggles the dock closed on a second press of the header button', () => {
  renderAt('/tasks/101', 101)
  const btn = screen.getByRole('button', { name: 'Pinned cards in this thread (1)' })
  fireEvent.click(btn)
  expect(screen.getByText('Pinned in this thread')).toBeDefined()
  fireEvent.click(btn)
  expect(screen.queryByText('Pinned in this thread')).toBeNull()
})

it('keeps a remembered-open dock off the task list page', () => {
  localStorage.setItem('echo:pin-dock-open', '1')
  renderAt('/')
  expect(screen.queryByRole('complementary')).toBeNull()
})

it('keeps a remembered-open dock closed in a thread with nothing pinned', () => {
  localStorage.setItem('echo:pin-dock-open', '1')
  renderAt('/tasks/303', 303)
  // No pins here means no header button to close it with, so it must not open.
  expect(screen.queryByRole('complementary')).toBeNull()
  expect(screen.queryByText(/Nothing pinned in this thread/)).toBeNull()
})

it('still honours a remembered-open dock in a thread that has pins', () => {
  localStorage.setItem('echo:pin-dock-open', '1')
  renderAt('/tasks/101', 101)
  expect(screen.getByText('Pinned in this thread')).toBeDefined()
})

it('places the fixed dock below the desktop title strip', () => {
  localStorage.setItem('echo:pin-dock-open', '1')
  renderAt('/tasks/101', 101)
  const aside = screen.getByRole('complementary')
  expect(aside.getAttribute('style') ?? '').toContain('--electron-titlebar')
})

it('renders the card pin untappable and invisible at rest', () => {
  render(
    <MemoryRouter initialEntries={['/tasks/101']}>
      <Pinnable taskNumber={101} cardId="draft-a">
        <div>A card body</div>
      </Pinnable>
    </MemoryRouter>,
  )
  const btn = screen.getByRole('button', { name: 'Pin this card' })
  // Hidden AND inert until the card is hovered/tapped or the button is
  // keyboard-focused — an invisible-but-tappable pin swallowed stray taps.
  expect(btn.className).toContain('opacity-0')
  expect(btn.className).toContain('pointer-events-none')
  expect(btn.className).toContain('group-hover/pin:opacity-100')
  expect(btn.className).toContain('group-hover/pin:pointer-events-auto')
})
