/**
 * Start-page preference plumbing. The server stores the choice in user
 * settings as "" (Home), "tab:<route>", or "app:<slug>" (opens the app's
 * launcher at /apps/<slug>; if it was unshared since, the launcher's own
 * error state explains and offers the way back).
 *
 * The redirect itself has to run BEFORE the router mounts (App.tsx), so the
 * last-known value is cached in localStorage and refreshed from /api/settings
 * on every app load and settings save. Worst case after changing it on
 * another device: one load lands on Home, every load after that is right.
 */

export const HOMEPAGE_CACHE_KEY = 'echo.homepage.v1'
const START_FLAG_KEY = 'echo.start.v1'

/** Tab routes a homepage may point at — keep in sync with AppNav/AppRoutes. */
export const HOMEPAGE_TABS: { value: string; route: string; label: string; adminOnly?: boolean }[] = [
  { value: '', route: '/', label: 'Home' },
  { value: 'tab:/apps', route: '/apps', label: 'Apps' },
  { value: 'tab:/tasks', route: '/tasks', label: 'Tasks' },
  // Stored values from before the Apps merge keep resolving.
  { value: 'tab:/skills', route: '/skills', label: 'Skills' },
  { value: 'tab:/integrations', route: '/integrations', label: 'Add app' },
  // Kept for stored settings that predate the Org tab's removal: the value
  // string is what lives in localStorage/the server, so it must keep working.
  { value: 'tab:/organization', route: '/settings/members', label: 'Organization', adminOnly: true },
]

/** An app target's slug shape. Kept identical to the server's
 *  `_HOMEPAGE_APP_RE_SRC` (storage.py) because this value also arrives from
 *  localStorage, which the person sitting at the browser can write: without
 *  the check, `app:../../anything` would be pasted straight into a route. */
const HOMEPAGE_APP_RE = /^app:([a-z0-9_]{1,64})$/

/** Resolve a stored homepage value to an in-app route, or null when it isn't
 *  resolvable here (an unknown tab, or a malformed app target).
 *
 *  An app target resolves to its launcher WITHOUT first checking the app is
 *  still visible to this viewer — that check costs a round trip before the
 *  router can mount, and the launcher already asks the server on arrival and
 *  shows "you can't open this app" with the way back. Being wrong here means
 *  one honest error screen, not a broken app. */
export function homepageRoute(value: string | null | undefined): string | null {
  const v = (value ?? '').trim()
  if (!v) return null
  const app = HOMEPAGE_APP_RE.exec(v)
  if (app) return `/apps/${app[1]}`
  const tab = HOMEPAGE_TABS.find(t => t.value === v)
  return tab ? tab.route : null
}

export function cacheHomepage(value: string | null | undefined) {
  try {
    localStorage.setItem(HOMEPAGE_CACHE_KEY, (value ?? '').trim())
  } catch {
    /* private mode etc. — the feature just degrades to Home */
  }
}

/**
 * On the tab's FIRST load of the app shell (per-tab flag, so reloads and
 * in-app navigation to Home stay on Home), and only when the entry URL is the
 * bare app root, return the route the user chose as their start page.
 */
export function consumeStartRedirect(pathname: string, basename: string): string | null {
  try {
    if (sessionStorage.getItem(START_FLAG_KEY)) return null
    sessionStorage.setItem(START_FLAG_KEY, '1')
    const bare = pathname.replace(/\/+$/, '')
    if (bare !== basename.replace(/\/+$/, '')) return null // deep link — respect it
    const route = homepageRoute(localStorage.getItem(HOMEPAGE_CACHE_KEY))
    return route && route !== '/' ? route : null
  } catch {
    return null
  }
}
