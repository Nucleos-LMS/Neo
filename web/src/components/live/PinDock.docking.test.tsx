import { expect, it, vi, afterEach, beforeEach } from 'vitest'
import { render, screen, fireEvent, act, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { PinDockFrame } from './PinDock'
import { Pinnable } from './Pinnable'
import { parsePopoutPath, popoutPath } from '../../lib/cardDock'
import type { Pin } from '../../lib/api'

// Card docking: browser and sign-in cards get "open
// in tray" and "pop out"; popping a card back in puts it at the TOP of the
// tray and OPENS the tray. Server order is the tray order, so these tests pin
// the client half: the right calls, the tray actually opening, and a pop-out
// that targets its own window per card.

const pinFn = vi.fn(async () => {})
const refreshFn = vi.fn(async () => {})
const PINS: Pin[] = [
  {
    task: 101, card_id: 'bw-1', pinned_at: 1, url: '/app/tasks/101',
    available: true, title: 'Browser thread', message: null,
  },
]

vi.mock('../../hooks/usePins', () => ({
  usePins: () => ({
    pins: PINS, pin: pinFn, unpin: vi.fn(), isPinned: () => false, refresh: refreshFn,
  }),
}))

beforeEach(() => {
  // Clear BEFORE, not just after: the previous test's "tray open" effect can
  // flush during teardown, AFTER afterEach's clear, and write
  // echo:pin-dock-open=1 back, so the next test mounts with the tray already
  // open (the ANOTHER-thread test failed ~1 in 4 runs; gate refusal on
  // selfmod/setup-card-layout).
  localStorage.clear()
  pinFn.mockClear()
  refreshFn.mockClear()
})
afterEach(() => localStorage.clear())

function renderThread(child: React.ReactNode = null) {
  return render(
    <MemoryRouter initialEntries={['/tasks/101']}>
      <PinDockFrame>
        <Routes>
          <Route path="/tasks/:taskNumber" element={<div>{child}</div>} />
        </Routes>
      </PinDockFrame>
    </MemoryRouter>,
  )
}

it('"Open in tray" pins the card (server puts it on top) and opens the tray', async () => {
  renderThread(
    <Pinnable taskNumber={101} cardId="bw-1" dockable>
      <div>card body</div>
    </Pinnable>,
  )
  expect(screen.queryByRole('complementary')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: /open this card in the tray/i }))
  await waitFor(() => expect(screen.getByRole('complementary')).toBeDefined(), { timeout: 4000 })
  expect(pinFn).toHaveBeenCalledWith(101, 'bw-1')
})

it('non-dockable cards keep only the pin button', () => {
  renderThread(
    <Pinnable taskNumber={101} cardId="mail-1">
      <div>card body</div>
    </Pinnable>,
  )
  expect(screen.queryByRole('button', { name: /open this card in the tray/i })).toBeNull()
  expect(screen.queryByRole('button', { name: /pop this card out/i })).toBeNull()
})

it('"Pop out" opens the card in its own named window', () => {
  const open = vi.spyOn(window, 'open').mockReturnValue(null)
  renderThread(
    <Pinnable taskNumber={101} cardId="bw-1" dockable>
      <div>card body</div>
    </Pinnable>,
  )
  fireEvent.click(screen.getByRole('button', { name: /pop this card out/i }))
  expect(open).toHaveBeenCalledTimes(1)
  const [url, name] = open.mock.calls[0]
  expect(String(url)).toMatch(/\/popout\/101\/bw-1$/)
  expect(name).toBe('echo-card-101-bw-1')
  open.mockRestore()
})

it('a pop-in announcement for THIS thread refreshes pins and opens the tray', async () => {
  renderThread()
  expect(screen.queryByRole('complementary')).toBeNull()
  act(() => {
    window.dispatchEvent(
      new MessageEvent('message', {
        data: { type: 'pop-in', task: 101, cardId: 'bw-1' },
        origin: window.location.origin,
      }),
    )
  })
  await waitFor(() => expect(screen.getByRole('complementary')).toBeDefined(), { timeout: 4000 })
  expect(refreshFn).toHaveBeenCalled()
})

it('a pop-in for ANOTHER thread refreshes but does not open this tray', async () => {
  renderThread()
  act(() => {
    window.dispatchEvent(
      new MessageEvent('message', {
        data: { type: 'pop-in', task: 999, cardId: 'x' },
        origin: window.location.origin,
      }),
    )
  })
  await waitFor(() => expect(refreshFn).toHaveBeenCalled(), { timeout: 4000 })
  expect(screen.queryByRole('complementary')).toBeNull()
})

it('a pop-in from a foreign origin is ignored', async () => {
  renderThread()
  act(() => {
    window.dispatchEvent(
      new MessageEvent('message', {
        data: { type: 'pop-in', task: 101, cardId: 'bw-1' },
        origin: 'https://evil.example',
      }),
    )
  })
  await new Promise(r => setTimeout(r, 20))
  expect(refreshFn).not.toHaveBeenCalled()
  expect(screen.queryByRole('complementary')).toBeNull()
})

it('popout paths round-trip, including card ids that need encoding', () => {
  const p = popoutPath(3904, 'selfmod--a/b c')
  expect(parsePopoutPath(p)).toEqual({ task: 3904, cardId: 'selfmod--a/b c' })
  expect(parsePopoutPath('/app/tasks/3904')).toBeNull()
  expect(parsePopoutPath('/app/popout/0/x')).toBeNull()
})
