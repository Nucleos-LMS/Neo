/* Settings > Build: the auto-ship panel must not wait on the slow
 * /api/selfmod/pending + /history read (the
 * "Auto-ship mine" switch took 19.6s to appear at 390px because NeoUpdates
 * returned null until that Promise.all settled). Only a 403 hides it. */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const api = vi.hoisted(() => ({
  listSelfmodPending: vi.fn(), listSelfmodHistory: vi.fn(),
}))
vi.mock('../lib/api', () => ({
  listSelfmodPending: api.listSelfmodPending,
  listSelfmodHistory: api.listSelfmodHistory,
  promoteSelfmod: vi.fn(), promoteSelfmodBatch: vi.fn(),
  resolveSelfmod: vi.fn(), retireSelfmod: vi.fn(),
}))
vi.mock('./AutoShipPanel', () => ({ AutoShipPanel: () => <div data-testid="auto-ship-panel" /> }))
vi.mock('./PromotionSteps', () => ({ LivePromotionSteps: () => null }))

import { NeoUpdates } from './NeoUpdates'

const view = () => render(<MemoryRouter><NeoUpdates /></MemoryRouter>)

beforeEach(() => {
  api.listSelfmodPending.mockReset()
  api.listSelfmodHistory.mockReset()
})

describe('NeoUpdates while the updates list is loading', () => {
  it('renders the auto-ship panel before /pending resolves', () => {
    api.listSelfmodPending.mockReturnValue(new Promise(() => {}))
    api.listSelfmodHistory.mockResolvedValue({ promotions: [] })
    view()
    expect(screen.getByTestId('auto-ship-panel')).toBeTruthy()
    expect(screen.getByText(/own updates/)).toBeTruthy()
    expect(screen.getByTestId('echo-updates-loading').textContent).toMatch(/Loading Neo.s updates/)
  })

  it('drops the loading line once the list arrives, keeping the panel', async () => {
    api.listSelfmodPending.mockResolvedValue({ branches: [], deploy_branch: 'main' })
    api.listSelfmodHistory.mockResolvedValue({ promotions: [] })
    view()
    expect(screen.getByTestId('echo-updates-loading')).toBeTruthy()
    await vi.waitFor(() => expect(screen.queryByTestId('echo-updates-loading')).toBeNull())
    expect(screen.getAllByTestId('auto-ship-panel')).toHaveLength(1)
    expect(screen.getByText(/own updates/)).toBeTruthy()
  })

  it('hides everything on a 403', async () => {
    api.listSelfmodPending.mockRejectedValue(Object.assign(new Error('forbidden'), { status: 403 }))
    api.listSelfmodHistory.mockResolvedValue({ promotions: [] })
    view()
    await vi.waitFor(() => expect(screen.queryByTestId('auto-ship-panel')).toBeNull())
    expect(screen.queryByText(/own updates/)).toBeNull()
  })
})
