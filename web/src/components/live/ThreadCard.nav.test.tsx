import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { HandsFreeContext, type HandsFree } from '../../lib/handsFree'
import { ThreadNavContext, type ThreadNav } from '../../lib/threadNav'

vi.mock('../../lib/api', async orig => ({
  ...(await orig<typeof import('../../lib/api')>()),
  getThreadCard: vi.fn(() => new Promise(() => {})),
}))

import { ThreadCard } from './ThreadCard'

function hf(active: boolean): HandsFree {
  return {
    active, state: active ? 'listening' : 'off', currentId: null, buffer: '', interim: '', hearing: false, pending: 0,
    editBuffer: () => {}, sendNow: () => {}, handoff: null, mic: active, error: null,
    start: () => {}, startListening: () => {}, stop: () => {},
  }
}

let path = ''
function Where() { path = useLocation().pathname; return null }

function mount(meta: Record<string, unknown>, active: boolean, nav: Partial<ThreadNav> = {}) {
  const value: ThreadNav = { go: vi.fn(), autoNav: null, cancelAutoNav: vi.fn(), ...nav }
  render(
    <MemoryRouter initialEntries={['/tasks/7']}>
      <HandsFreeContext.Provider value={hf(active)}>
        <ThreadNavContext.Provider value={value}>
          <Routes><Route path="*" element={<><Where /><ThreadCard meta={meta} hubTaskNumber={7} /></>} /></Routes>
        </ThreadNavContext.Provider>
      </HandsFreeContext.Provider>
    </MemoryRouter>,
  )
  return value
}

describe('ThreadCard — navigation card', () => {
  beforeEach(() => { path = '' })

  it('a plain hub card has no Go button', () => {
    mount({ type: 'thread', task: 42 }, true)
    expect(screen.queryByRole('button', { name: 'Go to task 42' })).toBeNull()
  })

  it('only a real navigate:true gets one (the server strips it for unreadable targets)', () => {
    mount({ type: 'thread', task: 42, navigate: 'true' }, true)
    expect(screen.queryByRole('button', { name: 'Go to task 42' })).toBeNull()
  })

  it('hands-free on: Go switches through the voice path (mic carried), not a bare route change', () => {
    const nav = mount({ type: 'thread', task: 42, navigate: true }, true)
    fireEvent.click(screen.getByRole('button', { name: 'Go to task 42' }))
    expect(nav.cancelAutoNav).toHaveBeenCalled()
    expect(nav.go).toHaveBeenCalledWith(42)
    expect(path).toBe('/tasks/7')
  })

  it('hands-free off: Go is an ordinary navigation', () => {
    const nav = mount({ type: 'thread', task: 42, navigate: true }, false)
    fireEvent.click(screen.getByRole('button', { name: 'Go to task 42' }))
    expect(nav.go).not.toHaveBeenCalled()
    expect(path).toBe('/tasks/42')
  })

  it('tapping the header while hands-free runs also carries the mic', () => {
    const nav = mount({ type: 'thread', task: 42 }, true)
    fireEvent.click(screen.getByRole('link'))
    expect(nav.go).toHaveBeenCalledWith(42)
  })

  it('while counting down it offers "Stay here"', () => {
    const nav = mount({ type: 'thread', task: 42, navigate: true }, true,
      { autoNav: { key: 'k', target: 42, phase: 'armed' } })
    expect(screen.getByText('I’ll ask before jumping.')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Stay here' }))
    expect(nav.cancelAutoNav).toHaveBeenCalled()
    expect(nav.go).not.toHaveBeenCalled()
  })
})
