/* The Build page paints from its last loaded state and never shows "nothing
 * open" because a load failed (a failed fetch must not be
 * rendered as an empty org). */
import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const api = vi.hoisted(() => ({
  listChangeRequests: vi.fn(),
  listSelfmodPending: vi.fn(),
}))
vi.mock('../../lib/api', () => ({
  listChangeRequests: api.listChangeRequests,
  listSelfmodPending: api.listSelfmodPending,
}))
vi.mock('../../components/NeoUpdates', () => ({ NeoUpdates: () => <div data-testid="console" /> }))
vi.mock('../../components/ChangeRequests', () => ({ ChangeRequestActions: () => null }))
vi.mock('./GateSettings', () => ({ GateSettings: () => null }))
vi.mock('../../components/AutoShipPanel', () => ({ AutoShipPanel: () => <div data-testid="auto-ship" /> }))

import { BuildPage } from './BuildPage'
import { notePaintUser, clearPaintCache } from '../../lib/paintCache'

const REQUEST = {
  request_id: 'r1', summary: 'Make the tiles glass', stage: 'awaiting_approval',
  status: 'awaiting_approval', requester_id: 'owner@example.com', created_at: 1000,
  task_number: 3702, origin_task: null, branch: 'selfmod/glass-2026-11-16', details: '',
}

function renderPage() {
  return render(<MemoryRouter><BuildPage /></MemoryRouter>)
}

beforeEach(() => {
  clearPaintCache()
  window.localStorage.clear()
  notePaintUser('owner@example.com')
  api.listChangeRequests.mockReset()
  api.listSelfmodPending.mockReset()
})

describe('BuildPage', () => {
  it('a failed load is an error with a retry, never "nothing open"', async () => {
    api.listChangeRequests.mockRejectedValue(Object.assign(new Error('unreachable'), { status: 0 }))
    api.listSelfmodPending.mockRejectedValue(Object.assign(new Error('unreachable'), { status: 0 }))
    renderPage()
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toMatch(/Could not refresh requests \+ branches/)
    expect(screen.queryByText(/Nothing open here/)).toBeNull()

    api.listChangeRequests.mockResolvedValue({ requests: [REQUEST], can_review: true })
    api.listSelfmodPending.mockResolvedValue({ branches: [] })
    fireEvent.click(screen.getByText('Retry'))
    await screen.findByText('Make the tiles glass')
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('a 403 on branches is an honest empty, not an error', async () => {
    api.listChangeRequests.mockResolvedValue({ requests: [], can_review: false })
    api.listSelfmodPending.mockRejectedValue(Object.assign(new Error('forbidden'), { status: 403 }))
    renderPage()
    await screen.findByText(/Nothing open here/)
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('paints the last loaded state before the fetch answers, and keeps it when the fetch fails', async () => {
    api.listChangeRequests.mockResolvedValue({ requests: [REQUEST], can_review: true })
    api.listSelfmodPending.mockResolvedValue({ branches: [] })
    const first = renderPage()
    await screen.findByText('Make the tiles glass')
    first.unmount()

    // Next visit: the network is down. The first frame is the last state.
    api.listChangeRequests.mockReturnValue(new Promise(() => {}))
    api.listSelfmodPending.mockReturnValue(new Promise(() => {}))
    const second = renderPage()
    expect(screen.getByText('Make the tiles glass')).toBeTruthy()
    second.unmount()

    api.listChangeRequests.mockRejectedValue(Object.assign(new Error('unreachable'), { status: 0 }))
    api.listSelfmodPending.mockRejectedValue(Object.assign(new Error('unreachable'), { status: 0 }))
    renderPage()
    await waitFor(() => expect(screen.getByRole('alert').textContent).toMatch(/Showing the last loaded state/))
    expect(screen.getByText('Make the tiles glass')).toBeTruthy()
  })

  // The auto-ship switch lived inside the ship console, which the page hides
  // on the "Build requests" tab and under any status chip but "Waiting on
  // you" -- so the setting "disappeared" depending on a filter.
  it('the auto-ship panel stays on the page whatever tab or status filter is picked', async () => {
    api.listChangeRequests.mockResolvedValue({ requests: [REQUEST], can_review: true })
    api.listSelfmodPending.mockResolvedValue({ branches: [] })
    renderPage()
    await screen.findByText('Make the tiles glass')
    expect(screen.getAllByTestId('auto-ship')).toHaveLength(1)
    fireEvent.click(screen.getByRole('tab', { name: /Build requests/ }))
    expect(screen.getAllByTestId('auto-ship')).toHaveLength(1)
    fireEvent.click(screen.getByRole('tab', { name: /^All/ }))
    fireEvent.click(screen.getByRole('button', { name: /In progress/ }))
    expect(screen.getAllByTestId('auto-ship')).toHaveLength(1)
  })
})
