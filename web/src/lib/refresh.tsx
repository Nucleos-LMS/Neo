import {
  createContext,
  useContext,
  useEffect,
  useRef,
  type RefObject,
} from 'react'

/**
 * The page refresh bus: how anything on a page asks for "load it all again".
 *
 * Three things drive it — the pull-to-refresh gesture (mobile), the Refresh
 * button in a page header, and the auto-sync tick — and they all run the SAME
 * set of loaders. The provider lives in components/PullToRefresh.tsx (it owns
 * the gesture and the spinner); the context and hooks live here so widgets can
 * subscribe without importing a component.
 *
 * EVERY LOADER, NOT THE LAST ONE. This bus used to hold a single handler, so
 * on a page built out of independent widgets — Home has seven — only whichever
 * registered last actually refreshed, and a pull silently left the other six
 * showing stale data. Handlers now live in a Set; a refresh runs them all and
 * settles when the slowest one does.
 */

export type RefreshOpts = {
  /** A HUMAN asked for this refresh (button / gesture) rather than a
   *  background tick, so loaders should bypass warm server caches
   *  (`?fresh=1`). Background ticks deliberately read the warm cache: that is
   *  what makes polling cheap enough to do at all. */
  fresh?: boolean
}

export type RefreshHandler = (opts?: RefreshOpts) => Promise<unknown> | void

export type RefreshBus = {
  /** Add a loader; returns the unregister function. */
  register: (h: RefreshHandler) => () => void
  /** Run every registered loader. Concurrent calls join the in-flight run. */
  refreshAll: (opts?: RefreshOpts) => Promise<void>
  /** epoch ms of the last completed refresh (0 before the first), read
   *  through a ref so timers can check it without re-subscribing. */
  lastRefreshAt: RefObject<number>
}

const NOOP_BUS: RefreshBus = {
  register: () => () => {},
  refreshAll: async () => {},
  lastRefreshAt: { current: 0 },
}

/** Bus identity is STABLE, so widgets that only register never re-render
 *  when a refresh runs. */
export const RefreshContext = createContext<RefreshBus>(NOOP_BUS)

/** Refresh STATE, split from the bus so a running refresh only re-renders the
 *  few components that display it (the button, the rainbow rule). */
export type RefreshState = {
  refreshing: boolean
  /** epoch ms of the last completed refresh; 0 before the first one. */
  lastRefreshAt: number
}

export const RefreshStateContext = createContext<RefreshState>({
  refreshing: false,
  lastRefreshAt: 0,
})

/** Register this widget's loader. It re-runs on pull-to-refresh, on the
 *  header Refresh button, and on every auto-sync tick. Each mounted
 *  registrant runs — widgets do NOT overwrite each other. */
export function useRefreshHandler(handler: RefreshHandler): void {
  // Keep the latest closure without re-registering every render. Written
  // AFTER the render commits, never during it.
  const latest = useRef(handler)
  useEffect(() => {
    latest.current = handler
  })
  const { register } = useContext(RefreshContext)
  useEffect(() => register(opts => latest.current(opts)), [register])
}

/** Run every registered loader on this page, plus the live refresh state.
 *  Drives the header Refresh button. */
export function useRefreshAll(): RefreshState & {
  refresh: (opts?: RefreshOpts) => Promise<void>
} {
  const { refreshAll } = useContext(RefreshContext)
  return { ...useContext(RefreshStateContext), refresh: refreshAll }
}

/**
 * Keep a page in sync without the user asking: re-run every registered loader
 * on an interval while the tab is VISIBLE, and once on return to the tab
 * (visibilitychange / window focus) so what you come back to isn't as old as
 * the tab is.
 *
 * Rules that keep it cheap and honest:
 *   • a hidden tab never polls — no work for a screen nobody is looking at,
 *     and no herd of background tabs hammering the warm caches;
 *   • returning to the tab refreshes only if the data is older than
 *     `intervalMs`, so an alt-tab every few seconds doesn't refetch;
 *   • ticks do NOT pass `fresh`. They read the warm server caches, which
 *     revalidate themselves in the background. Only a human tap forces.
 */
export function useAutoRefresh(intervalMs: number, enabled = true): void {
  const { refreshAll, lastRefreshAt } = useContext(RefreshContext)
  useEffect(() => {
    if (!enabled) return
    // No busy guard needed: refreshAll coalesces onto its in-flight run.
    const tick = () => {
      if (document.visibilityState !== 'visible') return
      void refreshAll()
    }
    const onReturn = () => {
      if (document.visibilityState !== 'visible') return
      const at = lastRefreshAt.current
      if (at && Date.now() - at < intervalMs) return // fresh enough already
      tick()
    }
    const iv = window.setInterval(tick, intervalMs)
    document.addEventListener('visibilitychange', onReturn)
    window.addEventListener('focus', onReturn)
    return () => {
      window.clearInterval(iv)
      document.removeEventListener('visibilitychange', onReturn)
      window.removeEventListener('focus', onReturn)
    }
  }, [refreshAll, lastRefreshAt, intervalMs, enabled])
}
