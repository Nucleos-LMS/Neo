import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { TaskListPage } from './TaskListPage'

/* The task list doubles as the left lane of an open thread on wide screens.
 * There it is 24rem wide, and its Call / New pills sat on top of the
 * Home · Tasks · Apps tabs (Avery: "these buttons probably
 * shouldn't be here for new and call on a task detail page"). Once the lane's
 * tabs went icon-only there was room for New again. */

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response('[]', { status: 200 }))
})
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

it('the Tasks page keeps its Call and New buttons', () => {
  render(<MemoryRouter><TaskListPage /></MemoryRouter>)
  expect(screen.getByRole('button', { name: 'New conversation' })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Call Neo' })).toBeTruthy()
})

it('the lane beside an open thread keeps New (icon only) but not Call', () => {
  // Avery: "there should still be a new task button as well so you
  // can create a new task from there". The tabs are icons in the lane now, so
  // a square New fits in the actions slot without covering them.
  render(<MemoryRouter><TaskListPage inLane /></MemoryRouter>)
  const nb = screen.getByRole('button', { name: 'New conversation' })
  expect(nb.closest('[data-top-bar-slot="actions"]')).toBeTruthy()
  expect(nb.textContent).toBe('')
  expect(screen.queryByRole('button', { name: 'Call Neo' })).toBeNull()
})

it('the lane has no collapse button of its own (the thread header toggle is the one)', () => {
  // Avery: "we don't need two collapse buttons. One should suffice."
  // The header toggle stays because it can also bring the lane back.
  render(<MemoryRouter><TaskListPage inLane /></MemoryRouter>)
  expect(screen.queryByRole('button', { name: 'Hide task list' })).toBeNull()
  expect(document.querySelector('[data-lane-hide]')).toBeNull()
})
