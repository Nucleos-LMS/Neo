/* A button-started Neo chat must OPEN WITH its seeded message. The opening
 * message used to go through the topic router, which can answer "this belongs
 * in thread N" with a picker instead of storing it; the hook ignored that and
 * swallowed errors, so Fix with Neo opened an empty chat. */
import { afterEach, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import type { ReactNode } from 'react'
import * as api from '../../lib/api'
import { OpenTaskPanelCtx, useStartNeoTask } from './shared'

afterEach(() => vi.restoreAllMocks())

function setup(open = vi.fn()) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <MemoryRouter><OpenTaskPanelCtx.Provider value={open}>{children}</OpenTaskPanelCtx.Provider></MemoryRouter>
  )
  return { open, ...renderHook(() => useStartNeoTask(), { wrapper }) }
}

it('seeds the new thread with force_new so the router cannot divert it', async () => {
  vi.spyOn(api, 'createTask').mockResolvedValue({ task_number: 41 })
  const post = vi.spyOn(api, 'postMessage').mockResolvedValue({ ok: true } as never)
  const { result, open } = setup()
  await act(async () => { await result.current.start('k', 'the error', 'Fix it') })
  expect(post).toHaveBeenCalledWith(41, 'the error', { forceNew: true })
  expect(open).toHaveBeenCalledWith({ task: 41, title: 'Fix it' })
  expect(result.current.error).toBeNull()
})

it('a held (disambiguation) reply is an error, not an empty chat', async () => {
  vi.spyOn(api, 'createTask').mockResolvedValue({ task_number: 42 })
  vi.spyOn(api, 'postMessage').mockResolvedValue({ ok: true, needs_disambiguation: true } as never)
  const { result, open } = setup()
  await act(async () => { await result.current.start('k', 'x', 't') })
  expect(open).not.toHaveBeenCalled()
  expect(result.current.error).toMatch(/not stored/)
})

it('a failed post surfaces its error', async () => {
  vi.spyOn(api, 'createTask').mockResolvedValue({ task_number: 43 })
  vi.spyOn(api, 'postMessage').mockRejectedValue(new Error('Send timed out'))
  const { result, open } = setup()
  await act(async () => { await result.current.start('k', 'x', 't') })
  expect(open).not.toHaveBeenCalled()
  expect(result.current.error).toBe('Send timed out')
})
