import { describe, it, expect, afterEach } from 'vitest'
import { render, screen, act, fireEvent } from '@testing-library/react'
import { MemoryRouter, Routes, Route, Link, useLocation } from 'react-router-dom'
import { canGoBack, parentPath, isBackSwipe, useSwipeBack, backLinkClick } from './goBack'
import { useNavigate } from 'react-router-dom'

describe('canGoBack', () => {
  it('reads React Router history idx', () => {
    expect(canGoBack({ idx: 2 })).toBe(true)
    expect(canGoBack({ idx: 0 })).toBe(false)
    expect(canGoBack(null)).toBe(false)
    expect(canGoBack({})).toBe(false)
  })
})

describe('parentPath (no-history fallback only)', () => {
  it.each([
    ['/', null],
    ['/tasks/3740', '/tasks'],
    ['/settings/build', '/settings'],
    ['/settings/build/selfmod/x-2026-11-19', '/settings/build'],
    ['/settings/general', '/settings'],
    ['/apps/build_app', '/apps'],
    ['/apps/foo/settings', '/apps/foo'],
    ['/apps', '/'],
  ])('%s -> %s', (p, want) => expect(parentPath(p)).toBe(want))
})

describe('isBackSwipe', () => {
  it('edge-anchored quick rightward flick', () => {
    expect(isBackSwipe(10, 300, 120, 310, 200)).toBe(true)
  })
  it('not from mid-screen, not vertical, not slow, not short', () => {
    expect(isBackSwipe(100, 300, 220, 300, 200)).toBe(false)
    expect(isBackSwipe(10, 300, 120, 400, 200)).toBe(false)
    expect(isBackSwipe(10, 300, 120, 300, 900)).toBe(false)
    expect(isBackSwipe(10, 300, 50, 300, 200)).toBe(false)
  })
})

function Where() { return <div data-testid="where">{useLocation().pathname}</div> }
function Shell() { useSwipeBack(); return <Where /> }

function swipe(x0: number, x1: number) {
  const t = (x: number) => ({ clientX: x, clientY: 300 }) as Touch
  act(() => {
    window.dispatchEvent(Object.assign(new Event('touchstart'), { touches: [t(x0)] }))
    window.dispatchEvent(Object.assign(new Event('touchend'), { changedTouches: [t(x1)] }))
  })
}

describe('useSwipeBack', () => {
  afterEach(() => window.history.replaceState(null, ''))

  it('goes to the PREVIOUS page (Apps -> Build -> swipe -> Apps), not the breadcrumb parent', () => {
    // MemoryRouter does not write window.history.state; the app's BrowserRouter does.
    window.history.replaceState({ idx: 1 }, '')
    render(
      <MemoryRouter initialEntries={['/apps', '/settings/build']} initialIndex={1}>
        <Shell />
      </MemoryRouter>,
    )
    expect(screen.getByTestId('where').textContent).toBe('/settings/build')
    swipe(10, 140)
    expect(screen.getByTestId('where').textContent).toBe('/apps')
  })

  it('falls back to the parent when there is no history (deep link)', () => {
    window.history.replaceState({ idx: 0 }, '')
    render(
      <MemoryRouter initialEntries={['/tasks/3740']}>
        <Shell />
      </MemoryRouter>,
    )
    swipe(10, 140)
    expect(screen.getByTestId('where').textContent).toBe('/tasks')
  })

  it('a cancelled touch (Safari\'s own edge-back) never fires a second back', () => {
    window.history.replaceState({ idx: 1 }, '')
    render(
      <MemoryRouter initialEntries={['/apps', '/settings/build']} initialIndex={1}>
        <Shell />
      </MemoryRouter>,
    )
    const t = (x: number) => ({ clientX: x, clientY: 300 }) as Touch
    act(() => {
      window.dispatchEvent(Object.assign(new Event('touchstart'), { touches: [t(10)] }))
      window.dispatchEvent(new Event('touchcancel'))
      window.dispatchEvent(Object.assign(new Event('touchend'), { changedTouches: [t(140)] }))
    })
    expect(screen.getByTestId('where').textContent).toBe('/settings/build')
  })

  it('ignores a swipe that starts mid-screen', () => {
    window.history.replaceState({ idx: 1 }, '')
    render(
      <MemoryRouter initialEntries={['/apps', '/settings/build']} initialIndex={1}>
        <Shell />
      </MemoryRouter>,
    )
    swipe(150, 300)
    expect(screen.getByTestId('where').textContent).toBe('/settings/build')
  })
})

function BackLinkPage() {
  const navigate = useNavigate()
  return <Link to="/settings" onClick={backLinkClick(navigate)}>back</Link>
}

describe('backLinkClick', () => {
  afterEach(() => window.history.replaceState(null, ''))
  const tree = (
    <MemoryRouter initialEntries={['/apps', '/settings/build']} initialIndex={1}>
      <Routes>
        <Route path="*" element={<><BackLinkPage /><Where /></>} />
      </Routes>
    </MemoryRouter>
  )
  it('returns to the previous page when there is one', () => {
    window.history.replaceState({ idx: 1 }, '')
    render(tree)
    fireEvent.click(screen.getByText('back'))
    expect(screen.getByTestId('where').textContent).toBe('/apps')
  })
  it('follows its own link when there is no history', () => {
    window.history.replaceState({ idx: 0 }, '')
    render(tree)
    fireEvent.click(screen.getByText('back'))
    expect(screen.getByTestId('where').textContent).toBe('/settings')
  })
})
