// The pane's "All browsers" menu lists every surface with who is
// driving it, picks only viewable ones, and an app run's tab opens read-only.
import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { AllBrowsersMenu } from './AllBrowsersMenu'
import {
  elsewhereCount,
  surfaceDev,
  surfaceRuntime,
  surfaceTitle,
  surfaceWhere,
  watchOnly,
  type Surface,
} from '../../lib/browserSurfaces'

const popup: Surface = {
  key: 'tab:POPUP001',
  type: 'tab',
  id: 'POPUP001',
  task: 13,
  runtime: 'desktop',
  device_id: 'air-1',
  device: 'Owners-MacBook-Air · avery',
  url: 'https://docs.site.example/view',
  title: 'Sample page',
  driver: 'app sample, task 13',
  app: 'sample',
  popup: true,
  live: true,
  viewable: true,
  here: false,
  run: { id: 'run1', slug: 'sample', task: 13, kind: 'device', state: 'running' },
}
const mine: Surface = {
  key: 'tab:PANE0001',
  type: 'tab',
  id: 'PANE0001',
  task: 4100,
  runtime: 'server',
  url: 'https://www.portal.example/',
  title: '',
  driver: 'task 4100',
  live: true,
  viewable: true,
  here: true,
}
const sandbox: Surface = {
  key: 'run:run2',
  type: 'run',
  runtime: 'sandbox',
  url: '',
  title: '',
  driver: 'app walker, task 12',
  app: 'walker',
  live: true,
  viewable: false,
  note: "Runs in Neo's sandboxed server browser; it has no live view.",
}

describe('browserSurfaces', () => {
  it('labels, places and routes each surface', () => {
    expect(surfaceTitle(popup)).toBe('Sample page')
    expect(surfaceTitle(mine)).toBe('portal.example')
    expect(surfaceWhere(popup)).toBe('Owners-MacBook-Air')
    expect(surfaceWhere(sandbox)).toBe('Neo cloud (sandbox)')
    expect(surfaceDev(popup)).toBe('desktop:air-1')
    expect(surfaceDev(mine)).toBe('server')
    expect(surfaceRuntime(popup)).toBe('Owners-MacBook-Air · avery')
    expect(surfaceRuntime(mine)).toBe('vps')
    expect(elsewhereCount([popup, mine, sandbox])).toBe(2)
  })

  it('opens an app run read-only, never a thread tab or a finished run', () => {
    expect(watchOnly(popup)).toBe(true)
    expect(watchOnly(mine)).toBe(false)
    expect(watchOnly({ ...popup, run: { ...popup.run!, state: 'ended' } })).toBe(false)
  })
})

describe('AllBrowsersMenu', () => {
  it('lists who drives each surface and picks a viewable one', () => {
    const onPick = vi.fn()
    render(<AllBrowsersMenu surfaces={[mine, popup, sandbox]} current="tab:PANE0001" onPick={onPick} />)
    fireEvent.click(screen.getByTestId('pane-all-browsers'))
    expect(screen.getByTestId('pane-all-browsers').textContent).toContain('All browsers · 2')
    const rows = screen.getAllByTestId('pane-surface')
    expect(rows.map(r => r.getAttribute('data-surface'))).toEqual(['tab:PANE0001', 'tab:POPUP001', 'run:run2'])
    expect(rows[1].textContent).toContain('app sample, task 13')
    expect(rows[1].textContent).toContain('popup')
    expect(rows[0].textContent).toContain('showing')
    fireEvent.click(rows[2])
    expect(onPick).not.toHaveBeenCalled()
    expect(screen.getByRole('status').textContent).toContain('no live view')
    fireEvent.click(rows[1])
    expect(onPick).toHaveBeenCalledWith(popup)
    expect(screen.queryByTestId('pane-all-browsers-menu')).toBeNull()
  })
})
