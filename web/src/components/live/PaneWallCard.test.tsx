import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'

const open = vi.fn()
vi.mock('../../lib/browserPane', () => ({
  openBrowserPane: (...a: unknown[]) => open(...a),
  getBrowserPane: () => null,
}))

import { PaneWallCard, paneRuntime } from './PaneWallCard'

const wall = {
  type: 'pane', draft_id: 'pane-ab12', task: 4180, tab: 'T1', runtime: 'desktop',
  device: 'Owners-MacBook-Air.local', url: 'https://accounts.google.com/v3/signin/challenge/pwd',
  kind: 'password', site: 'accounts.google.com',
  ask: 'Enter your password for accounts.google.com in the live browser.', state: 'waiting_on_you',
}

describe('PaneWallCard', () => {
  beforeEach(() => open.mockReset())

  it('one tap opens that live pane on its own browser, taking over', () => {
    render(<PaneWallCard meta={wall} taskNumber={1} />)
    expect(screen.getByText(/Enter your password for accounts.google.com/)).toBeTruthy()
    expect(screen.getByTestId('pane-wall-state').textContent).toMatch(/continues by itself/)
    fireEvent.click(screen.getByRole('button', { name: /Open the live browser/ }))
    expect(open).toHaveBeenCalledWith(4180, wall.url,
      { runtime: 'Owners-MacBook-Air.local', takeover: true })
  })

  it('maps the server runtime to the pane picker', () => {
    expect(paneRuntime({ runtime: 'server' })).toBe('vps')
    expect(paneRuntime({ runtime: 'desktop', device: 'Mac' })).toBe('Mac')
    expect(paneRuntime({})).toBe('auto')
  })

  it('a done card reads done and offers no button', () => {
    render(<PaneWallCard meta={{ ...wall, state: 'done' }} taskNumber={1} />)
    expect(screen.getByTestId('pane-wall-state').textContent).toBe('Done')
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('a home-VM wall opens the pane on that VM tab', () => {
    const vmWall = { ...wall, runtime: 'home_vm', device_id: 'paired-air', device: 'Air', tab: '901' }
    render(<PaneWallCard meta={vmWall} taskNumber={1} />)
    fireEvent.click(screen.getByRole('button', { name: /Open the home VM/ }))
    expect(open).toHaveBeenCalledWith(4180, wall.url, { vm: 'paired-air' })
  })
})
