import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import { CircleNotch } from '@phosphor-icons/react'
import {
  RefreshContext,
  RefreshStateContext,
  type RefreshBus,
  type RefreshHandler,
  type RefreshOpts,
  type RefreshState,
} from '../lib/refresh'

/**
 * Custom pull-to-refresh for the installed-app shell — and the provider for
 * the page refresh bus (lib/refresh.tsx), which the header Refresh button and
 * auto-sync tick share with this gesture.
 *
 * Locking the shell against rubber-band overscroll (index.css:
 * `overscroll-behavior: none`) also kills the browser's NATIVE
 * pull-to-refresh — so we reimplement it ourselves inside the one real
 * scroll container (#root). It works in BOTH directions:
 *   • pull DOWN from the very top, or
 *   • pull UP from the very bottom (end of the list)
 * past a threshold and release → every loader registered on the page re-runs.
 *
 * Material-style: the page content and the sticky nav DON'T move. A spinner
 * descends from just below the fixed nav (top pull) or rises from the bottom
 * edge (bottom pull), tracking the drag and spinning while the loaders run.
 */

const THRESHOLD = 64 // px of pull (post-resistance) that arms a refresh
const MAX_PULL = 96 // clamp the gesture distance we track
const RESIST = 0.5 // drag resistance — finger travels 2x the spinner
const REST = 26 // spinner descent while it spins during the refresh

export function PullToRefresh({ children }: { children: ReactNode }) {
  const handlers = useRef(new Set<RefreshHandler>()).current
  const [state, setState] = useState<RefreshState>({ refreshing: false, lastRefreshAt: 0 })
  // Same value as state.lastRefreshAt, reachable from a timer without making
  // that timer a subscriber (see useAutoRefresh). It starts at mount rather
  // than 0 because the widgets load their data on mount: treating that as
  // "never refreshed" made the first tab-focus refetch a page that was
  // seconds old. state.lastRefreshAt stays 0 so the header's "Updated …"
  // label only claims a refresh that actually ran.
  const lastRefreshAt = useRef(0)
  useEffect(() => {
    if (!lastRefreshAt.current) lastRefreshAt.current = Date.now()
  }, [])
  // The in-flight refresh, shared so a gesture, a button tap and an auto tick
  // that land together join ONE run instead of stacking three fetch storms.
  const running = useRef<{ p: Promise<void>; fresh: boolean } | null>(null)

  const register = useCallback((h: RefreshHandler) => {
    handlers.add(h)
    return () => {
      handlers.delete(h)
    }
  }, [handlers])

  const run = useCallback((fresh: boolean): Promise<void> => {
    const hs = [...handlers]
    if (hs.length === 0) return Promise.resolve()
    setState(s => (s.refreshing ? s : { ...s, refreshing: true }))
    // allSettled: one widget's failing endpoint must never abort the others
    // or leave the spinner stuck on.
    const p = Promise.allSettled(
      hs.map(h => Promise.resolve(h(fresh ? { fresh: true } : undefined))),
    )
      .then(() => undefined)
      .finally(() => {
        // Only the LATEST run ends the spinner — a forced run chained behind
        // this one keeps it spinning until the data the user asked for lands.
        if (running.current?.p !== p) return
        running.current = null
        lastRefreshAt.current = Date.now()
        setState({ refreshing: false, lastRefreshAt: lastRefreshAt.current })
      })
    running.current = { p, fresh }
    return p
  }, [handlers])

  const refreshAll = useCallback((opts?: RefreshOpts): Promise<void> => {
    const fresh = !!opts?.fresh
    const cur = running.current
    // A CHEAP RUN MUST NOT ANSWER FOR A FORCED ONE. Joining whatever is in
    // flight looks like the same de-dupe, but when the in-flight run is a
    // background tick (no `fresh`) and the user just tapped Refresh, the tap
    // silently became a cache read — the button reporting "Updated just now"
    // over data it never revalidated, which is the whole bug this change
    // exists to fix. Join only when the in-flight run is at least as fresh as
    // what is being asked for; otherwise queue the forced run behind it.
    if (cur && (cur.fresh || !fresh)) return cur.p
    if (cur) {
      const chained = cur.p.catch(() => {}).then(() => run(true))
      running.current = { p: chained, fresh: true }
      return chained
    }
    return run(fresh)
  }, [run])

  // Identity is stable (handlers is a ref'd Set), so registering widgets never
  // re-render when a refresh runs — and the gesture listeners below, bound
  // once, can depend on it without going stale.
  const bus = useMemo<RefreshBus>(
    () => ({ register, refreshAll, lastRefreshAt }),
    [register, refreshAll],
  )

  // `pull` is signed: > 0 pulling down from the top, < 0 pulling up from the
  // bottom. It only drives the SPINNER — content and nav stay put.
  const [pull, setPull] = useState(0)
  const [refreshing, setRefreshing] = useState(false)
  const [dragging, setDragging] = useState(false)
  // Bottom of the page's sticky nav, in viewport px, so the spinner lands
  // just below it instead of on top of it. Measured at gesture start.
  const [navBottom, setNavBottom] = useState(56)

  // Mirrors for use inside event handlers (which close over stale state).
  const pullRef = useRef(0)
  const refreshingRef = useRef(false)
  const setPullBoth = (v: number) => {
    pullRef.current = v
    setPull(v)
  }

  useEffect(() => {
    const scroller = document.getElementById('root')
    if (!scroller) return

    let startY = 0
    let dir: 0 | 1 | -1 = 0 // 1 = pulling from top, -1 = pulling from bottom
    const atTop = () => scroller.scrollTop <= 0
    const atBottom = () =>
      scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 1

    // True when the touch is inside a NESTED scrollable element (e.g. the chat
    // thread's own scroll area). PTR must leave those to native scrolling —
    // otherwise its non-passive touchmove preventDefault()s and the inner area
    // can't scroll (it was blocking the task thread entirely).
    const inNestedScroller = (target: EventTarget | null): boolean => {
      let n = target as HTMLElement | null
      while (n && n !== scroller) {
        if (n.nodeType === 1) {
          const oy = getComputedStyle(n).overflowY
          if ((oy === 'auto' || oy === 'scroll') && n.scrollHeight > n.clientHeight + 1) {
            return true
          }
        }
        n = n.parentElement
      }
      return false
    }

    const onStart = (e: TouchEvent) => {
      if (refreshingRef.current || e.touches.length !== 1) return
      if (inNestedScroller(e.target)) {
        dir = 0
        return
      }
      startY = e.touches[0].clientY
      dir = atTop() ? 1 : atBottom() ? -1 : 0
      if (dir === 1) {
        // Measure the sticky nav so the spinner sits just beneath it.
        const hdr = scroller.querySelector('header')
        const b = hdr?.getBoundingClientRect().bottom ?? 0
        if (b > 0) setNavBottom(b)
      }
    }

    const onMove = (e: TouchEvent) => {
      if (!dir || refreshingRef.current) return
      const dy = e.touches[0].clientY - startY

      if (dir === 1) {
        // Pulling DOWN from the top.
        if (dy <= 0 || !atTop()) {
          if (pullRef.current !== 0) setPullBoth(0)
          if (!atTop()) dir = 0
          return
        }
        if (e.cancelable) e.preventDefault()
        setDragging(true)
        setPullBoth(Math.min(MAX_PULL, dy * RESIST))
      } else {
        // Pulling UP from the bottom (dy negative).
        if (dy >= 0 || !atBottom()) {
          if (pullRef.current !== 0) setPullBoth(0)
          if (!atBottom()) dir = 0
          return
        }
        if (e.cancelable) e.preventDefault()
        setDragging(true)
        setPullBoth(-Math.min(MAX_PULL, -dy * RESIST))
      }
    }

    const onEnd = () => {
      if (!dir) return
      const armedDir = dir
      dir = 0
      setDragging(false)
      if (Math.abs(pullRef.current) >= THRESHOLD) {
        refreshingRef.current = true
        setRefreshing(true)
        setPullBoth(armedDir === 1 ? REST : -REST)
        // A pull is a human asking for the newest data, so it forces past the
        // warm server caches exactly like the header Refresh button.
        Promise.resolve(refreshAll({ fresh: true }))
          .catch(() => {})
          .finally(() => {
            refreshingRef.current = false
            setRefreshing(false)
            setPullBoth(0)
          })
      } else {
        setPullBoth(0)
      }
    }

    // touchmove must be non-passive so preventDefault() can take over scroll.
    scroller.addEventListener('touchstart', onStart, { passive: true })
    scroller.addEventListener('touchmove', onMove, { passive: false })
    scroller.addEventListener('touchend', onEnd, { passive: true })
    scroller.addEventListener('touchcancel', onEnd, { passive: true })
    return () => {
      scroller.removeEventListener('touchstart', onStart)
      scroller.removeEventListener('touchmove', onMove)
      scroller.removeEventListener('touchend', onEnd)
      scroller.removeEventListener('touchcancel', onEnd)
    }
  }, [refreshAll])

  const fromBottom = pull < 0
  const mag = Math.abs(pull)
  const progress = Math.min(1, mag / THRESHOLD)
  const armedToFire = mag >= THRESHOLD || refreshing
  // How far the spinner has descended (top) / risen (bottom) into view.
  const travel = 8 + (refreshing ? REST : Math.min(mag, MAX_PULL))
  // Anchor below the fixed nav for a top pull; above the bottom edge for a
  // bottom pull. The content underneath never moves.
  const anchor = fromBottom
    ? { bottom: 0, transform: `translateY(${-travel}px)` }
    : { top: navBottom, transform: `translateY(${travel - 4}px)` }

  return (
    <RefreshContext.Provider value={bus}>
      <RefreshStateContext.Provider value={state}>
      <div
        aria-hidden={pull === 0 && !refreshing}
        style={{
          position: 'fixed',
          left: 0,
          right: 0,
          height: 40,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          pointerEvents: 'none',
          zIndex: 30,
          opacity: refreshing ? 1 : progress,
          transition: dragging
            ? 'opacity .1s linear'
            : 'transform .28s cubic-bezier(.22,1,.36,1), opacity .2s ease',
          ...anchor,
        }}
      >
        <span
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            width: 34,
            height: 34,
            borderRadius: 999,
            background: 'var(--color-paper, #fff)',
            boxShadow: '0 4px 14px -6px rgba(0,0,0,.45), 0 0 0 1px rgba(128,118,102,.18)',
            color: 'var(--color-echo-deep, #0F766E)',
          }}
        >
          <CircleNotch
            size={18}
            weight="bold"
            className={refreshing ? 'animate-spin' : undefined}
            style={
              refreshing
                ? undefined
                : {
                    transform: `rotate(${progress * 270 * (fromBottom ? -1 : 1)}deg)`,
                    transition: dragging ? 'none' : 'transform .28s ease',
                    opacity: armedToFire ? 1 : 0.8,
                  }
            }
          />
        </span>
      </div>

        {children}
      </RefreshStateContext.Provider>
    </RefreshContext.Provider>
  )
}
