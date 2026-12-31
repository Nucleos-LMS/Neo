/**
 * Stay signed in on iOS.
 *
 * The server remembers "this browser signs in with Microsoft as X" in a
 * cookie (neo_login_hint) so a signed-out visit can go straight back through
 * Microsoft without the sign-in page. Avery's iPhone home-screen app kept
 * cold-launching with ZERO cookies — that one included — while the app's own
 * storage survived. So the same fact lives here too, and a 401 sends it along
 * as /login?login_hint=<email>. It is only ever a hint to Microsoft; Microsoft
 * still decides who is signed in.
 *
 * Loop guard: if we already tried within RETRY_MS and are signed out again
 * (the browser is refusing to keep the cookie at all), go to the plain sign-in
 * page instead of bouncing through Microsoft forever.
 */
const KEY = 'neo_login_hint'
const TRIED = 'neo_relogin_at'
const RETRY_MS = 2 * 60 * 1000

function ls(): Storage | null {
  try { return window.localStorage } catch { return null }
}

export function rememberLogin(provider?: string | null, email?: string | null): void {
  const s = ls()
  if (!s) return
  try {
    if (provider === 'microsoft' && email) {
      s.setItem(KEY, JSON.stringify({ p: provider, e: email.trim().toLowerCase() }))
    }
  } catch { /* storage full / disabled: the cookie path still works */ }
}

export function forgetLogin(): void {
  const s = ls()
  if (!s) return
  try { s.removeItem(KEY); s.removeItem(TRIED) } catch { /* ok */ }
}

/** The page the signed-out user was trying to reach, as a same-origin path
 *  INCLUDING the hash (/app/apps/sample_app#/issues
 *  opened signed out landed on Home after sign-in, because the 401 bounce
 *  sent a bare /login and the server fell back to /app/). The server never
 *  sees a fragment, so only the SPA can carry it. None for the home page
 *  and the sign-in page itself: nothing worth returning to. */
export function returnPath(loc: { pathname: string; search: string; hash: string } | null =
  typeof window !== 'undefined' ? window.location : null): string | null {
  if (!loc) return null
  const path = loc.pathname || '/'
  if (!path.startsWith('/') || path.startsWith('//')) return null
  if (path === '/' || path === '/app' || path === '/app/') return null
  if (path.startsWith('/login') || path.startsWith('/auth/') || path.startsWith('/logout')) return null
  const full = path + (loc.search || '') + (loc.hash || '')
  return full.length > 2000 ? path : full
}

function withNext(target: string, next: string | null): string {
  if (!next) return target
  return target + (target.includes('?') ? '&' : '?') + 'next=' + encodeURIComponent(next)
}

/** Where a 401 should send the browser. */
export function signedOutTarget(now: number = Date.now(), next: string | null = returnPath()): string {
  const s = ls()
  if (!s) return withNext('/login', next)
  try {
    const raw = s.getItem(KEY)
    const hint = raw ? JSON.parse(raw) : null
    const email = hint && hint.p === 'microsoft' && typeof hint.e === 'string' ? hint.e : ''
    if (!email) return withNext('/login', next)
    const last = Number(s.getItem(TRIED) || 0)
    if (last && now - last < RETRY_MS) return withNext('/login?manual=1', next)
    s.setItem(TRIED, String(now))
    return withNext(`/login?login_hint=${encodeURIComponent(email)}`, next)
  } catch {
    return withNext('/login', next)
  }
}

/** Where a 401 should send this page, or null when it must stay put.
 *  Never from the sign-in page itself: a 401 there is a page that is SUPPOSED
 *  to be signed out, and redirecting it to /login reloads it forever (
 *  the iOS app flashing black about every 300 ms on /login). */
export function signedOutRedirect(pathname: string, now: number = Date.now(),
  next: string | null = returnPath()): string | null {
  if (/^\/login(\/|$)/.test(pathname || '')) return null
  return signedOutTarget(now, next)
}
