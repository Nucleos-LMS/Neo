/**
 * Which OS is this browser on? One answer for every install / setup prompt
 * (Avery: an iPad was told to download the Mac desktop app).
 *
 * iPadOS Safari asks for the DESKTOP site by default, so its user agent says
 * "Macintosh; Intel Mac OS X" with no "iPad" in it. The tell is touch: no Mac
 * has a touchscreen, so a Mac UA with more than one touch point is an iPad.
 *
 *   mac      — macOS browser or the Neo desktop app on a Mac
 *   windows  — Windows browser or the Neo desktop app on Windows
 *   ios      — iPhone / iPad / iPod (including iPad in desktop mode)
 *   android  — Android phone or tablet
 *   other    — Linux, ChromeOS, unknown: no native Neo app exists
 */
export type ClientPlatform = 'mac' | 'windows' | 'ios' | 'android' | 'other'

export function detectPlatform(env?: { ua?: string; maxTouchPoints?: number }): ClientPlatform {
  const nav = typeof navigator !== 'undefined' ? navigator : undefined
  const ua = env?.ua ?? nav?.userAgent ?? ''
  const touch = env?.maxTouchPoints ?? nav?.maxTouchPoints ?? 0
  if (/iPhone|iPad|iPod/i.test(ua)) return 'ios'
  if (/Android/i.test(ua)) return 'android'
  if (/Macintosh|Mac OS X/i.test(ua)) return touch > 1 && !/Electron/i.test(ua) ? 'ios' : 'mac'
  if (/Windows NT/i.test(ua) && !/Windows Phone/i.test(ua)) return 'windows'
  return 'other'
}

/** A computer the Neo desktop app exists for. */
export function hasNativeApp(p: ClientPlatform): boolean {
  return p === 'mac' || p === 'windows'
}

/** Inside the native Neo shell (the Capacitor iOS/Android app from the App
 *  Store / TestFlight). Its WKWebView looks exactly like iPad Safari, so the UA
 *  can't tell; the injected bridge can (Avery: the TestFlight app
 *  was told to "Add Neo to your Home Screen"). */
export function isNativeShell(win?: Window): boolean {
  const w = win ?? (typeof window !== 'undefined' ? window : undefined)
  if (!w) return false
  const cap = (w as unknown as { Capacitor?: { isNativePlatform?: () => boolean } }).Capacitor
  try { return !!cap?.isNativePlatform?.() } catch { return false }
}

/** How Neo is running here: the native app, an installed PWA, or a tab. */
export type ClientSurface = 'native' | 'pwa' | 'browser' | 'desktop'

export function clientSurface(): ClientSurface {
  if (isNativeShell()) return 'native'
  if (typeof navigator !== 'undefined' && /Electron/i.test(navigator.userAgent)) return 'desktop'
  if (isPwaWindow()) return 'pwa'
  return 'browser'
}

function isPwaWindow(): boolean {
  if (typeof window === 'undefined') return false
  const mq = typeof window.matchMedia === 'function' && window.matchMedia('(display-mode: standalone)').matches
  return !!mq || (navigator as unknown as { standalone?: boolean }).standalone === true
}

/** Running as an installed app (native shell, Home Screen / PWA window), not a
 *  browser tab. Every install nudge keys off this, so the native app counts. */
export function isStandaloneApp(): boolean {
  return isNativeShell() || isPwaWindow()
}
