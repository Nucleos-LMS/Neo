import { useEffect } from 'react'
import { useLocation, useNavigate, type NavigateFunction } from 'react-router-dom'

/**
 * "Back" means the page you were on — not a hardcoded parent.
 *
 * Avery: Apps → Build opened /settings/build and a
 * swipe did nothing, and its back link jumped up the breadcrumb to the
 * Settings menu instead of returning to Apps. In the installed iOS PWA there
 * is no browser back gesture, so the app owns it — once, for every page.
 *
 * History first; the URL's parent only when there is no in-app history
 * behind this page (a deep link from a notification or a pasted URL), so a
 * swipe never dead-ends and never leaves the app.
 */

/** React Router stores its own position in history.state.idx; > 0 means an
 *  earlier entry in THIS app session exists to go back to. */
export function canGoBack(state: unknown = typeof window !== 'undefined' ? window.history.state : null): boolean {
  const idx = (state as { idx?: unknown } | null)?.idx
  return typeof idx === 'number' && idx > 0
}

/** The URL one level up, for the no-history case. null at the app root. */
export function parentPath(pathname: string): string | null {
  const p = pathname.replace(/\/+$/, '') || '/'
  if (p === '/') return null
  if (/^\/tasks\/[^/]+/.test(p)) return '/tasks'
  if (/^\/settings\/build\/.+/.test(p)) return '/settings/build'
  if (/^\/settings\/[^/]+/.test(p)) return '/settings'
  const cut = p.slice(0, p.lastIndexOf('/'))
  return cut || '/'
}

/** Go to the previous page; fall back to the parent when there is none.
 *  Returns false when there is nowhere to go (root, no history). */
export function goBack(navigate: NavigateFunction, pathname: string, state?: unknown): boolean {
  if (canGoBack(state === undefined ? window.history.state : state)) {
    navigate(-1)
    return true
  }
  const up = parentPath(pathname)
  if (up == null) return false
  navigate(up, { replace: true })
  return true
}

/** Edge-anchored rightward flick, mostly horizontal, reasonably quick — the
 *  same thresholds the task page used since it first had this gesture. */
export function isBackSwipe(x0: number, y0: number, x1: number, y1: number, ms: number): boolean {
  const dx = x1 - x0
  const dy = y1 - y0
  return x0 <= 48 && dx > 70 && Math.abs(dy) < 50 && ms < 600
}

/** Mount ONCE at the app shell: a left-edge swipe-right goes back on every
 *  page (settings panes, Build branch pages, app pages, tasks). */
export function useSwipeBack(enabled = true): void {
  const navigate = useNavigate()
  const { pathname } = useLocation()
  useEffect(() => {
    if (!enabled) return
    let x0 = 0
    let y0 = 0
    let t0 = 0
    let armed = false
    const onStart = (e: TouchEvent) => {
      // One finger only: a pinch or two-finger scroll is never "back".
      armed = e.touches.length === 1
      if (!armed) return
      const t = e.touches[0]
      x0 = t.clientX
      y0 = t.clientY
      t0 = Date.now()
    }
    // iOS Safari (not installed) runs its own edge-back and cancels our
    // touches — never fire a second back on top of the browser's.
    const onCancel = () => { armed = false }
    const onEnd = (e: TouchEvent) => {
      if (!armed) return
      armed = false
      const t = e.changedTouches[0]
      if (isBackSwipe(x0, y0, t.clientX, t.clientY, Date.now() - t0)) {
        goBack(navigate, pathname)
      }
    }
    window.addEventListener('touchstart', onStart, { passive: true })
    window.addEventListener('touchcancel', onCancel, { passive: true })
    window.addEventListener('touchend', onEnd, { passive: true })
    return () => {
      window.removeEventListener('touchstart', onStart)
      window.removeEventListener('touchcancel', onCancel)
      window.removeEventListener('touchend', onEnd)
    }
  }, [navigate, pathname, enabled])
}

/** onClick for a visible back link: keep its `to` as the no-history
 *  fallback (and for open-in-new-tab), but go to the previous page when
 *  there is one. A modified click (⌘/ctrl/shift/middle) keeps the link. */
export function backLinkClick(navigate: NavigateFunction) {
  return (e: { preventDefault(): void; metaKey?: boolean; ctrlKey?: boolean; shiftKey?: boolean; button?: number }) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || (e.button ?? 0) !== 0) return
    if (!canGoBack()) return
    e.preventDefault()
    navigate(-1)
  }
}
