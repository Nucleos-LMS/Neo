import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import type { Msg, Pin } from '../../lib/api'

// PIN ANYTHING (Avery): "Navigate back or reload the
// thread ... it doesn't show that same interactive browser you had opened ...
// It'd be nice if when you open it, it pins itself automatically ... so you can
// click it to open that browser again. And you should be able to pin anything.
// Any message, any card." These pin the three visible consequences.

const h = vi.hoisted(() => ({
  pins: [] as Pin[],
  pin: vi.fn(async () => {}),
  pinBrowserPane: vi.fn(async () => {}),
}))

vi.mock('../../hooks/usePins', () => ({
  usePins: () => ({
    pins: h.pins,
    pin: h.pin,
    unpin: vi.fn(),
    isPinned: () => false,
    refresh: vi.fn(),
  }),
  pinBrowserPane: h.pinBrowserPane,
}))
// The live pane itself (a websocket to a remote browser) is out of scope.
vi.mock('./BrowserPane', () => ({
  BrowserPane: ({ url }: { url: string }) => <div data-testid="live-pane">{url}</div>,
}))

import { MessageList } from './MessageList'
import { PinDockFrame, LiveActionCard } from './PinDock'
import { closeBrowserPane, getBrowserPane, openBrowserPane } from '../../lib/browserPane'

beforeEach(() => {
  h.pins = []
  h.pin.mockClear()
  h.pinBrowserPane.mockClear()
  closeBrowserPane()
  localStorage.setItem('echo:pin-dock-open', '1')
})
afterEach(() => {
  closeBrowserPane()
  localStorage.clear()
})

const noop = async () => {}

function msg(over: Partial<Msg>): Msg {
  return { id: 11, kind: 'message', body: 'The tunnel is up', created_at: 1764000000, ...over } as Msg
}

it('opening a page in the browser pane pins it, so a reload can bring it back', () => {
  openBrowserPane(3894, 'https://windows.cloud.microsoft/', { runtime: 'desktop' })
  expect(h.pinBrowserPane).toHaveBeenCalledWith(3894, 'https://windows.cloud.microsoft/', { runtime: 'desktop' })
})

it('a connect-card sign-in pane (no URL) does not pin itself — the card is the pin', () => {
  openBrowserPane(3894, '', { platform: 'bill' })
  expect(h.pinBrowserPane).not.toHaveBeenCalled()
})

it('every saved chat message carries a pin, and it pins that row', () => {
  render(
    <MessageList
      taskNumber={3894}
      messages={[msg({ id: 11 }), msg({ id: 12, is_owner: true, body: 'mine' })]}
      onSendDraft={noop}
      onConfirmAction={noop}
    />,
  )
  const buttons = screen.getAllByRole('button', { name: 'Pin this message' })
  expect(buttons).toHaveLength(2)
  fireEvent.click(buttons[0])
  expect(h.pin).toHaveBeenCalledWith(3894, 'msg:11')
})

it('a message still in flight (no saved id) gets no pin — nothing to point at', () => {
  render(
    <MessageList
      taskNumber={3894}
      messages={[msg({ id: 'tmp-1' as unknown as number })]}
      onSendDraft={noop}
      onConfirmAction={noop}
    />,
  )
  expect(screen.queryByRole('button', { name: 'Pin this message' })).toBeNull()
})

it('a pinned message renders its text in the dock', () => {
  render(<LiveActionCard task={3894} message={msg({ body: 'Pinned words' })} reload={() => {}} />)
  expect(screen.getByText('Pinned words')).toBeDefined()
})

function renderThread() {
  return render(
    <MemoryRouter initialEntries={['/tasks/3894']}>
      <PinDockFrame>
        <Routes>
          <Route path="/tasks/:taskNumber" element={<span>Thread page</span>} />
        </Routes>
      </PinDockFrame>
    </MemoryRouter>,
  )
}

const PANE_PIN: Pin = {
  task: 3894, card_id: 'pane', pinned_at: 1, url: '/app/tasks/3894', available: true,
  title: 'Desktop demo', message: null,
  pane: { url: 'https://windows.cloud.microsoft/', runtime: 'desktop' },
}

it('after a reload the pinned browser is in the dock, and one tap reopens the same session', () => {
  h.pins = [PANE_PIN]
  renderThread()
  expect(screen.getByText('windows.cloud.microsoft')).toBeDefined()
  fireEvent.click(screen.getByRole('button', { name: 'Open browser' }))
  expect(getBrowserPane()).toMatchObject({
    task: 3894, url: 'https://windows.cloud.microsoft/', runtime: 'desktop', takeover: true,
  })
  // Now the pane is open, it is not listed a second time as a pin row.
  expect(screen.getByTestId('live-pane')).toBeDefined()
  expect(screen.queryByRole('button', { name: 'Open browser' })).toBeNull()
})
