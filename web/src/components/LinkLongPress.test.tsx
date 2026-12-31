import type { ReactElement } from 'react'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { TabsProvider, useTabs } from '../lib/tabs'
import { closeBrowserPane, getBrowserPane } from '../lib/browserPane'
import LinkLongPress, { LONG_PRESS_MS, TOUCH_LONG_PRESS_MS, neoLinkProps } from './LinkLongPress'

function Probe() {
  const { tabs } = useTabs()
  const loc = useLocation()
  return <p data-testid="probe">{tabs.length}|{loc.pathname}{loc.search}</p>
}

function setup(link: ReactElement) {
  return render(
    <MemoryRouter initialEntries={['/tasks/1']}>
      <TabsProvider>
        <LinkLongPress />
        <Routes><Route path="*" element={<><Probe />{link}</>} /></Routes>
      </TabsProvider>
    </MemoryRouter>,
  )
}

function press(el: Element, ms: number) {
  fireEvent.pointerDown(el, { button: 0, isPrimary: true, pointerType: 'touch', clientX: 50, clientY: 50 })
  act(() => { vi.advanceTimersByTime(ms) })
  fireEvent.pointerUp(el, { pointerType: 'touch' })
}

describe('LinkLongPress', () => {
  beforeEach(() => { vi.useFakeTimers(); sessionStorage.clear(); window.history.replaceState({}, '', '/') })
  afterEach(() => { vi.useRealTimers(); closeBrowserPane(); vi.restoreAllMocks(); window.history.replaceState({}, '', '/') })

  it('long-press on an in-app link -> "Open in new Neo tab" opens it in a NEW tab', () => {
    setup(<a href="/tasks/42">task 42</a>)
    const a = screen.getByText('task 42')
    press(a, LONG_PRESS_MS + 10)
    // the click that ends the press must not ALSO follow the link
    const click = new MouseEvent('click', { bubbles: true, cancelable: true })
    a.dispatchEvent(click)
    expect(click.defaultPrevented).toBe(true)
    fireEvent.click(screen.getByRole('menuitem', { name: /Open in new Neo tab/ }))
    expect(screen.getByTestId('probe').textContent).toBe('2|/tasks/42')
  })

  it('iOS pointercancel mid-hold (native gesture claims the touch) does NOT lose the menu', () => {
    setup(<a href="https://example.com/x">ext</a>)
    const a = screen.getByText('ext')
    fireEvent.pointerDown(a, { button: 0, isPrimary: true, pointerType: 'touch', clientX: 50, clientY: 50 })
    fireEvent.pointerCancel(a, { pointerType: 'touch' })
    act(() => { vi.advanceTimersByTime(TOUCH_LONG_PRESS_MS + 10) })
    expect(screen.getByTestId('link-menu')).toBeTruthy()
  })

  it('a stray scroll during a touch hold (thread streaming) does not cancel it', () => {
    setup(<a href="https://example.com/x">ext</a>)
    const a = screen.getByText('ext')
    fireEvent.pointerDown(a, { button: 0, isPrimary: true, pointerType: 'touch', clientX: 50, clientY: 50 })
    fireEvent.scroll(window)
    act(() => { vi.advanceTimersByTime(TOUCH_LONG_PRESS_MS + 10) })
    expect(screen.getByTestId('link-menu')).toBeTruthy()
  })

  it('the finger actually moving (a real scroll) still cancels a touch hold', () => {
    setup(<a href="https://example.com/x">ext</a>)
    const a = screen.getByText('ext')
    fireEvent.pointerDown(a, { button: 0, isPrimary: true, pointerType: 'touch', clientX: 50, clientY: 50 })
    fireEvent.touchMove(a, { touches: [{ clientX: 50, clientY: 90 }] })
    act(() => { vi.advanceTimersByTime(LONG_PRESS_MS + 10) })
    expect(screen.queryByTestId('link-menu')).toBeNull()
  })

  it('lifting the finger before the hold time is a tap, not a menu', () => {
    setup(<a href="https://example.com/x">ext</a>)
    const a = screen.getByText('ext')
    fireEvent.pointerDown(a, { button: 0, isPrimary: true, pointerType: 'touch', clientX: 50, clientY: 50 })
    fireEvent.touchEnd(a, { touches: [] })
    act(() => { vi.advanceTimersByTime(LONG_PRESS_MS + 10) })
    expect(screen.queryByTestId('link-menu')).toBeNull()
  })

  it('a short tap is an ordinary click: no menu, nothing swallowed', () => {
    setup(<a href="/tasks/42">task 42</a>)
    const a = screen.getByText('task 42')
    press(a, 100)
    act(() => { vi.advanceTimersByTime(LONG_PRESS_MS) })
    expect(screen.queryByTestId('link-menu')).toBeNull()
    const click = new MouseEvent('click', { bubbles: true, cancelable: true })
    a.dispatchEvent(click)
    expect(click.defaultPrevented).toBe(false)
  })

  it('a Neo attachment opens in the /view tab', () => {
    setup(<a href="/api/tasks/9/attachments/x.png">shot</a>)
    press(screen.getByText('shot'), LONG_PRESS_MS + 10)
    fireEvent.click(screen.getByRole('menuitem', { name: /Open in new Neo tab/ }))
    expect(screen.getByTestId('probe').textContent).toBe(
      '2|/view?src=' + encodeURIComponent('/api/tasks/9/attachments/x.png'))
  })

  it('OFF a thread an external site gets browser + copy (no right pane to open it in)', () => {
    setup(<a href="https://example.com/">ext</a>)
    press(screen.getByText('ext'), LONG_PRESS_MS + 10)
    expect(screen.getByTestId('link-menu')).toBeTruthy()
    expect(screen.queryByRole('menuitem', { name: /Neo tab/ })).toBeNull()
    expect(screen.getByRole('menuitem', { name: /Open in browser/ })).toBeTruthy()
  })

  it('moving the finger (a scroll) cancels the press', () => {
    setup(<a href="/tasks/42">task 42</a>)
    const a = screen.getByText('task 42')
    fireEvent.pointerDown(a, { button: 0, isPrimary: true, pointerType: 'touch', clientX: 50, clientY: 50 })
    fireEvent.pointerMove(a, { clientX: 50, clientY: 80 })
    act(() => { vi.advanceTimersByTime(LONG_PRESS_MS + 10) })
    expect(screen.queryByTestId('link-menu')).toBeNull()
  })

  it('right-click on a link opens the Neo menu (desktop right click)', () => {
    setup(<a href="/tasks/42">task 42</a>)
    const a = screen.getByText('task 42')
    const ev = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 40, clientY: 40 })
    act(() => { a.dispatchEvent(ev) })
    expect(ev.defaultPrevented).toBe(true)
    fireEvent.click(screen.getByRole('menuitem', { name: /Open in new Neo tab/ }))
    expect(screen.getByTestId('probe').textContent).toBe('2|/tasks/42')
  })

  it('Shift+right-click keeps the browser menu', () => {
    setup(<a href="/tasks/42">task 42</a>)
    const a = screen.getByText('task 42')
    const ev = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, shiftKey: true })
    act(() => { a.dispatchEvent(ev) })
    expect(ev.defaultPrevented).toBe(false)
    expect(screen.queryByTestId('link-menu')).toBeNull()
  })

  it('right-click off any link is untouched', () => {
    setup(<p>plain text</p>)
    const ev = new MouseEvent('contextmenu', { bubbles: true, cancelable: true })
    act(() => { screen.getByText('plain text').dispatchEvent(ev) })
    expect(ev.defaultPrevented).toBe(false)
    expect(screen.queryByTestId('link-menu')).toBeNull()
  })

  it('a coded tap target with data-neo-href (a task row, a button) gets the menu too', () => {
    setup(<button type="button" {...neoLinkProps('/tasks/77', 'Quarterly plan')}>row</button>)
    const b = screen.getByText('row')
    press(b, LONG_PRESS_MS + 10)
    expect(screen.getByTestId('link-menu').textContent).toContain('Quarterly plan')
    fireEvent.click(screen.getByRole('menuitem', { name: /Open in new Neo tab/ }))
    expect(screen.getByTestId('probe').textContent).toBe('2|/tasks/77')
  })

  // The menu is ADDED to, never
  // replaced, and long-press must survive the browser pane having been used.
  const items = () => screen.getAllByRole('menuitem').map(e => e.textContent?.trim())

  it('the menu keeps every item: outside link in a thread = Open in new Neo tab + Open in browser + Copy link', () => {
    window.history.replaceState({}, '', '/app/tasks/4201')
    setup(<><a href="https://example.com/renewal">ext</a><a href="/tasks/12">task 12</a></>)
    press(screen.getByText('ext'), TOUCH_LONG_PRESS_MS + 10)
    expect(items()).toEqual(['Open in new Neo tab', 'Open in browser', 'Copy link'])
    fireEvent.keyDown(window, { key: 'Escape' })
    press(screen.getByText('task 12'), TOUCH_LONG_PRESS_MS + 10)
    expect(items()).toEqual(['Open in new Neo tab', 'Open in browser tab', 'Copy link'])
  })

  // Avery: "What happened to the open in new Neo tab option?"
  it('outside link: "Open in new Neo tab" opens a NEW right-pane tab (not window.open, not the current tab)', () => {
    window.history.replaceState({}, '', '/app/tasks/4201')
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)
    vi.spyOn(globalThis, 'fetch').mockImplementation(() => Promise.resolve(new Response('{}')))
    const href = 'https://drive.google.com/file/d/abc/view'
    setup(<a href={href}>Q4 plan</a>)
    press(screen.getByText('Q4 plan'), TOUCH_LONG_PRESS_MS + 10)
    fireEvent.click(screen.getByRole('menuitem', { name: 'Open in new Neo tab' }))
    expect(getBrowserPane()).toMatchObject({ task: 4201, url: href, newTab: true })
    expect(getBrowserPane()?.tab).toBeUndefined()
    expect(open).not.toHaveBeenCalled()
    // no Neo app tab was opened and the page did not move
    expect(screen.getByTestId('probe').textContent).toBe('1|/tasks/1')
    expect(screen.queryByTestId('link-menu')).toBeNull()
  })

  it('outside link via right-click in a thread offers the pane tab too', () => {
    window.history.replaceState({}, '', '/app/tasks/4201')
    setup(<a href="https://example.com/x">ext</a>)
    const ev = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 40, clientY: 40 })
    act(() => { screen.getByText('ext').dispatchEvent(ev) })
    expect(items()).toEqual(['Open in new Neo tab', 'Open in browser', 'Copy link'])
  })

  it('iOS touchcancel mid-hold (its text loupe claims the touch) does NOT lose the menu', () => {
    setup(<a href="https://example.com/x">ext</a>)
    const a = screen.getByText('ext')
    fireEvent.pointerDown(a, { button: 0, isPrimary: true, pointerType: 'touch', clientX: 50, clientY: 50 })
    fireEvent.pointerCancel(a, { pointerType: 'touch' })
    fireEvent.touchCancel(a, { touches: [], changedTouches: [{ identifier: 1, clientX: 50, clientY: 50 }] })
    act(() => { vi.advanceTimersByTime(TOUCH_LONG_PRESS_MS + 10) })
    expect(screen.getByTestId('link-menu')).toBeTruthy()
  })

  it('after a touchcancel, a scroll (the finger, now native) still ends the press', () => {
    setup(<a href="https://example.com/x">ext</a>)
    const a = screen.getByText('ext')
    fireEvent.pointerDown(a, { button: 0, isPrimary: true, pointerType: 'touch', clientX: 50, clientY: 50 })
    fireEvent.touchCancel(a, { touches: [], changedTouches: [{ identifier: 1, clientX: 50, clientY: 50 }] })
    fireEvent.scroll(window)
    act(() => { vi.advanceTimersByTime(TOUCH_LONG_PRESS_MS + 10) })
    expect(screen.queryByTestId('link-menu')).toBeNull()
  })

  it('a stale touch still listed from an earlier gesture does not read as the finger moving', () => {
    setup(<a href="https://example.com/x">ext</a>)
    const a = screen.getByText('ext')
    fireEvent.pointerDown(a, { button: 0, isPrimary: true, pointerType: 'touch', clientX: 50, clientY: 50 })
    const ghost = { identifier: 7, clientX: 300, clientY: 600 }
    const finger = { identifier: 8, clientX: 51, clientY: 51 }
    fireEvent.touchMove(a, { touches: [ghost, finger], changedTouches: [finger] })
    act(() => { vi.advanceTimersByTime(TOUCH_LONG_PRESS_MS + 10) })
    expect(screen.getByTestId('link-menu')).toBeTruthy()
  })

  it('a non-primary touch with no press in flight still opens the menu (browser lost an earlier touch)', () => {
    setup(<a href="https://example.com/x">ext</a>)
    const a = screen.getByText('ext')
    fireEvent.pointerDown(a, { button: 0, isPrimary: false, pointerType: 'touch', clientX: 50, clientY: 50 })
    act(() => { vi.advanceTimersByTime(TOUCH_LONG_PRESS_MS + 10) })
    expect(screen.getByTestId('link-menu')).toBeTruthy()
  })

  it('a second finger during a press (pinch) cancels it', () => {
    setup(<a href="https://example.com/x">ext</a>)
    const a = screen.getByText('ext')
    fireEvent.pointerDown(a, { button: 0, isPrimary: true, pointerType: 'touch', clientX: 50, clientY: 50 })
    fireEvent.pointerDown(a, { button: 0, isPrimary: false, pointerType: 'touch', clientX: 90, clientY: 90 })
    act(() => { vi.advanceTimersByTime(TOUCH_LONG_PRESS_MS + 10) })
    expect(screen.queryByTestId('link-menu')).toBeNull()
  })

  it('lifting the finger before the hold time still cancels (changedTouches, not touches.length)', () => {
    setup(<a href="https://example.com/x">ext</a>)
    const a = screen.getByText('ext')
    fireEvent.pointerDown(a, { button: 0, isPrimary: true, pointerType: 'touch', clientX: 50, clientY: 50 })
    const ghost = { identifier: 7, clientX: 300, clientY: 600 }
    fireEvent.touchEnd(a, { touches: [ghost], changedTouches: [{ identifier: 8, clientX: 50, clientY: 50 }] })
    act(() => { vi.advanceTimersByTime(TOUCH_LONG_PRESS_MS + 10) })
    expect(screen.queryByTestId('link-menu')).toBeNull()
  })
})
