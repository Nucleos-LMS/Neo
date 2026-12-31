import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, fireEvent, act } from '@testing-library/react'
import { SwipeableRow } from './SwipeableRow'

// The Tasks list sits on the topo + soft colour glows. A row
// that is solid at rest paints an opaque slab over them, so the row must be
// transparent at rest and solid only while it is covering its actions.
const rowOf = () => screen.getByText('Row body').parentElement as HTMLElement

afterEach(() => vi.useRealTimers())

describe('SwipeableRow background', () => {
  it('is transparent at rest so the page backdrop shows through', () => {
    render(<SwipeableRow onOpen={() => {}} onDelete={() => {}}><span>Row body</span></SwipeableRow>)
    expect(rowOf().className).toContain('bg-transparent')
    expect(rowOf().className).not.toContain('bg-canvas')
  })

  it('turns solid once its actions are revealed', () => {
    vi.useFakeTimers()
    render(<SwipeableRow onOpen={() => {}} onDelete={() => {}}><span>Row body</span></SwipeableRow>)
    fireEvent.pointerDown(rowOf(), { clientX: 200, clientY: 10, pointerId: 1 })
    act(() => { vi.advanceTimersByTime(600) }) // long-press reveals the actions
    expect(rowOf().className).toContain('bg-canvas')
  })
})

describe('SwipeableRow as a link', () => {
  it('long-press on a link row does NOT reveal the actions (the link menu owns it)', () => {
    vi.useFakeTimers()
    render(<SwipeableRow onOpen={() => {}} onDelete={() => {}} linkProps={{ 'data-neo-href': '/app/tasks/5' }}><span>Row body</span></SwipeableRow>)
    expect(rowOf().getAttribute('data-neo-href')).toBe('/app/tasks/5')
    fireEvent.pointerDown(rowOf(), { clientX: 200, clientY: 10, pointerId: 1 })
    act(() => { vi.advanceTimersByTime(600) })
    expect(rowOf().className).toContain('bg-transparent')
  })

  it('a right mouse button never opens the row', () => {
    const onOpen = vi.fn()
    render(<SwipeableRow onOpen={onOpen} onDelete={() => {}}><span>Row body</span></SwipeableRow>)
    fireEvent.pointerDown(rowOf(), { clientX: 200, clientY: 10, pointerId: 1, button: 2, pointerType: 'mouse' })
    fireEvent.pointerUp(rowOf(), { pointerId: 1, button: 2, pointerType: 'mouse' })
    expect(onOpen).not.toHaveBeenCalled()
  })
})
