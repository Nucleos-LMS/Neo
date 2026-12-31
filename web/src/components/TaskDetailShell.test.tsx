import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, act, fireEvent } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const laneProps: Record<string, unknown>[] = []
vi.mock('../pages/TaskListPage', () => ({
  TaskListPage: (props: Record<string, unknown>) => {
    laneProps.push(props)
    return <div data-testid="lane" />
  },
}))
vi.mock('../pages/TaskChatPage', () => ({
  TaskChatPage: ({ lane }: { lane?: { open: boolean; toggle: () => void } }) => (
    <button data-testid="toggle" onClick={lane?.toggle}>{lane ? (lane.open ? 'open' : 'closed') : 'none'}</button>
  ),
}))

import { TaskDetailShell } from './TaskDetailShell'
import { openBrowserPane, closeBrowserPane } from '../lib/browserPane'

function setup(width: number) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: width })
  window.matchMedia = ((q: string) => ({
    matches: q.includes('1024') ? width >= 1024 : false,
    media: q, addEventListener: () => {}, removeEventListener: () => {},
  })) as unknown as typeof window.matchMedia
  return render(
    <MemoryRouter initialEntries={['/tasks/3894']}>
      <Routes><Route path="/tasks/:taskNumber" element={<TaskDetailShell />} /></Routes>
    </MemoryRouter>,
  )
}

describe('TaskDetailShell lane', () => {
  beforeEach(() => { localStorage.clear(); closeBrowserPane() })

  it('header toggle collapses and restores the lane', () => {
    setup(1366)
    expect(screen.queryByTestId('lane')).not.toBeNull()
    fireEvent.click(screen.getByTestId('toggle'))
    expect(screen.queryByTestId('lane')).toBeNull()
    expect(localStorage.getItem('echo-lane-open')).toBe('0')
    fireEvent.click(screen.getByTestId('toggle'))
    expect(screen.queryByTestId('lane')).not.toBeNull()
  })

  it('the lane gets no hide callback: the header toggle is the only collapse control', () => {
    // Avery: "we don't need two collapse buttons. One should suffice."
    laneProps.length = 0
    setup(1366)
    expect(laneProps.length).toBeGreaterThan(0)
    expect(laneProps.every(p => !('onHideLane' in p))).toBe(true)
  })

  it('opening the browser pane on an iPad-width screen hides the lane, closing brings it back', () => {
    setup(1366)
    act(() => openBrowserPane(3894, 'https://example.com'))
    expect(screen.queryByTestId('lane')).toBeNull()
    expect(screen.getByTestId('toggle').textContent).toBe('closed')
    // the remembered preference is untouched by the auto-hide
    expect(localStorage.getItem('echo-lane-open')).toBeNull()
    fireEvent.click(screen.getByTestId('toggle'))
    expect(screen.queryByTestId('lane')).not.toBeNull()
    act(() => closeBrowserPane())
    expect(screen.queryByTestId('lane')).not.toBeNull()
  })

  it('a wide desktop keeps the lane when the pane opens', () => {
    setup(1920)
    act(() => openBrowserPane(3894, 'https://example.com'))
    expect(screen.queryByTestId('lane')).not.toBeNull()
  })

  it('a pane for another task does not hide this lane', () => {
    setup(1366)
    act(() => openBrowserPane(1, 'https://example.com'))
    expect(screen.queryByTestId('lane')).not.toBeNull()
  })
})
