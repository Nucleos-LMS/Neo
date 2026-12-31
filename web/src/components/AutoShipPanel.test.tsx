/* Auto-ship says WHY each card is waiting (cards sat
 * for hours behind a stale row and nothing on screen said so), and the panel
 * never silently vanishes (it rendered nothing while a 22s read
 * was in flight and on any error). Only a real 403 hides it. */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const api = vi.hoisted(() => ({
  getAutoShip: vi.fn(), setAutoShip: vi.fn(), getAutoShipQueue: vi.fn(),
}))
vi.mock('../lib/api', () => ({
  getAutoShip: api.getAutoShip, setAutoShip: api.setAutoShip,
  getAutoShipQueue: api.getAutoShipQueue,
}))

import { AutoShipPanel } from './AutoShipPanel'

const now = Math.floor(Date.now() / 1000)
const settings = {
  enabled: true, batch: '5', wait_mins: '15', max_load: '0.85', mine: true,
  options: { batch: ['5'], wait_mins: ['15'], max_load: ['0.85'] },
}
const queue = {
  waiting: 1, oldest_since: now - 60,
  cards: [
    { branch: 'selfmod/load-held-2026-12-03', task_number: 11, since: now - 60, state: 'waiting',
      hold: { reason: 'load', load: 0.92, max_load: 0.85, until: now + 1800 } },
    { branch: 'selfmod/conflicted-2026-12-03', task_number: 12, since: now - 600, state: 'refused',
      hold: { reason: 'refused', detail: 'merge conflict' } },
  ],
}
const view = () => render(<MemoryRouter><AutoShipPanel /></MemoryRouter>)

function deferred<T>() {
  let resolve!: (v: T) => void
  const p = new Promise<T>(r => { resolve = r })
  return { p, resolve }
}

describe('AutoShipPanel', () => {
  beforeEach(() => { vi.resetAllMocks() })

  it('lists each card with its hold reason (queue cached in the payload)', async () => {
    api.getAutoShip.mockResolvedValue({ ...settings, queue })
    view()
    expect(await screen.findByText(/Held: box load 0\.92 > 0\.85/)).toBeTruthy()
    expect(screen.getByText('Refused: merge conflict. Needs Neo to resolve.')).toBeTruthy()
    expect(screen.getByText('Load held').getAttribute('href')).toBe('/tasks/11')
    expect(api.getAutoShipQueue).not.toHaveBeenCalled()
  })

  it('shows a loading row while settings load, then the switch', async () => {
    const d = deferred<unknown>()
    api.getAutoShip.mockReturnValue(d.p)
    api.getAutoShipQueue.mockResolvedValue({ queue })
    view()
    expect(screen.getByText('Loading auto-ship settings...')).toBeTruthy()
    d.resolve({ ...settings, queue_pending: true })
    expect(await screen.findByRole('switch', { name: 'Auto-ship mine' })).toBeTruthy()
    expect(await screen.findByText(/Held: box load 0\.92 > 0\.85/)).toBeTruthy()
    expect(api.getAutoShipQueue).toHaveBeenCalledTimes(1)
  })

  it('renders the switches before a slow queue answers', async () => {
    api.getAutoShip.mockResolvedValue({ ...settings, queue_pending: true })
    api.getAutoShipQueue.mockReturnValue(new Promise(() => {}))
    view()
    expect(await screen.findByRole('switch', { name: 'Auto-ship mine' })).toBeTruthy()
    expect(screen.getByText('Checking your waiting cards...')).toBeTruthy()
  })

  it('shows the error and retries', async () => {
    api.getAutoShip.mockRejectedValueOnce(Object.assign(new Error('Neo is restarting'), { status: 503 }))
    api.getAutoShip.mockResolvedValueOnce({ ...settings, queue })
    view()
    expect(await screen.findByText(/Couldn.t load auto-ship settings: Neo is restarting/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByRole('switch', { name: 'Auto-ship mine' })).toBeTruthy()
    expect(api.getAutoShip).toHaveBeenCalledTimes(2)
  })

  it('hides only on a real 403 (not a super admin)', async () => {
    api.getAutoShip.mockRejectedValue(Object.assign(new Error('forbidden'), { status: 403 }))
    const { container } = view()
    await vi.waitFor(() => expect(container.innerHTML).toBe(''))
    expect(screen.queryByText(/Couldn.t load/)).toBeNull()
  })

  it('a failed queue read says so with a retry, switches still shown', async () => {
    api.getAutoShip.mockResolvedValue({ ...settings, queue_pending: true })
    api.getAutoShipQueue.mockRejectedValueOnce(new Error('timeout'))
    api.getAutoShipQueue.mockResolvedValueOnce({ queue })
    view()
    expect(await screen.findByText(/Couldn.t read your waiting cards: timeout/)).toBeTruthy()
    expect(screen.getByRole('switch', { name: 'Auto-ship mine' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText(/Held: box load 0\.92 > 0\.85/)).toBeTruthy()
    expect(api.getAutoShipQueue).toHaveBeenLastCalledWith(undefined, true)
  })
})
