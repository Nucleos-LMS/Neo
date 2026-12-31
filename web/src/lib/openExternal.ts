/**
 * Open a URL in the SYSTEM browser, not an in-app viewer (Avery:
 * "make the open in browser option open this in an external browser not a
 * weird connected to Neo in app browser").
 *
 * On iOS, `window.open` from the installed Home Screen app does not reach
 * Safari: WebKit shows its own in-app browser sheet, signed in to nothing,
 * and you have to find a second "Open in Safari" button inside it. The
 * `x-safari-https://` scheme (iOS 17+) hands the URL straight to Safari. If
 * the page is still visible a moment later the scheme did nothing (an older
 * iOS), so we fall back to `window.open` and the user still gets the page.
 *
 * Everywhere else (desktop, Android, a Safari tab) `window.open(_blank)`
 * already is the real browser.
 *
 * Pure decision (`externalUrlFor`) + a thin side-effecting wrapper, so the
 * choice is unit-testable without a DOM.
 */
import { detectPlatform, isStandaloneApp } from './platform'

/** The URL to hand the OS: an x-safari-* URL when Neo is running as an iOS
 *  APP (Home Screen or the native shell), else the URL itself. A plain Safari
 *  tab is already the real browser — `window.open` gives a new Safari tab. */
export function externalUrlFor(href: string, env: { ios: boolean; app: boolean }): string {
  if (!env.ios || !env.app) return href
  if (href.startsWith('https://')) return 'x-safari-' + href
  if (href.startsWith('http://')) return 'x-safari-' + href
  return href
}

export const FALLBACK_MS = 900

export function openExternal(href: string): void {
  const target = externalUrlFor(href, { ios: detectPlatform() === 'ios', app: runningAsApp() })
  if (target === href) {
    window.open(href, '_blank', 'noopener,noreferrer')
    return
  }
  // iOS: hand it to Safari. In a plain Safari tab that is the same browser;
  // in the Home Screen app it LEAVES the app (page goes hidden) — that is the
  // success signal. Still visible after FALLBACK_MS = the scheme was ignored.
  let left = false
  const onHide = () => { if (document.visibilityState === 'hidden') left = true }
  document.addEventListener('visibilitychange', onHide)
  window.setTimeout(() => {
    document.removeEventListener('visibilitychange', onHide)
    if (!left) window.open(href, '_blank', 'noopener,noreferrer')
  }, FALLBACK_MS)
  window.location.href = target
}

function runningAsApp(): boolean {
  const cap = (window as unknown as { Capacitor?: { isNativePlatform?: () => boolean } }).Capacitor
  return isStandaloneApp() || !!cap?.isNativePlatform?.()
}
