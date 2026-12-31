/**
 * Downloads inside the iOS app: tapping the image
 * viewer's Download in the iOS app TRAPPED him. The <a download> link
 * navigated the whole WKWebView to the file: no X, no swipe back, and nothing
 * was saved. WKWebView in the Capacitor shell (and an iOS Home Screen app)
 * has no browser chrome around the page and does not honour `download`, so a
 * download link there is a one-way navigation.
 *
 * Fix, one place for every download link in the SPA: inside an iOS app, a
 * click on any <a download> is intercepted. The file is fetched (with the
 * session cookie, keeping the link's sig=) and handed to the iOS share sheet
 * (Save Image / Save to Files / AirDrop). If the share sheet can't take files,
 * the link opens in Safari instead, which does download. The app page itself
 * never navigates. Everywhere else (desktop, Android, a Safari tab) the link
 * behaves exactly as before.
 */
import { detectPlatform, isStandaloneApp } from './platform'
import { openExternal } from './openExternal'

/** Pure decision: does a download link need the in-app path here? */
export function needsAppDownload(env: { ios: boolean; app: boolean }): boolean {
  return env.ios && env.app
}

function inIosApp(): boolean {
  return needsAppDownload({ ios: detectPlatform() === 'ios', app: isStandaloneApp() })
}

/** The anchor a click landed in, when it is a download link. */
export function downloadAnchor(target: EventTarget | null): HTMLAnchorElement | null {
  const el = target instanceof Element ? target : null
  const a = el?.closest('a[download]') as HTMLAnchorElement | null
  if (!a || !a.getAttribute('href')) return null
  return a
}

function fileNameFor(a: HTMLAnchorElement): string {
  const attr = (a.getAttribute('download') || '').trim()
  if (attr) return attr
  try {
    const last = new URL(a.href, window.location.href).pathname.split('/').filter(Boolean).pop()
    if (last) return decodeURIComponent(last)
  } catch { /* fall through */ }
  return 'download'
}

type ShareNav = {
  canShare?: (d: { files?: File[] }) => boolean
  share?: (d: { files?: File[]; title?: string }) => Promise<void>
}

/** Fetch the file and give it to the share sheet; else open it in Safari.
 *  Resolves to what happened, for tests and logging. */
export async function saveInApp(
  href: string,
  name: string,
  deps: { fetch?: typeof fetch; nav?: ShareNav; openExternal?: (u: string) => void } = {},
): Promise<'shared' | 'cancelled' | 'external'> {
  const f = deps.fetch ?? fetch.bind(window)
  const nav = deps.nav ?? (navigator as unknown as ShareNav)
  const ext = deps.openExternal ?? openExternal
  const abs = new URL(href, window.location.href).href
  try {
    if (typeof nav.share === 'function' && typeof File !== 'undefined') {
      const res = await f(abs, { credentials: 'include' })
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const blob = await res.blob()
      const file = new File([blob], name, { type: blob.type || 'application/octet-stream' })
      if (!nav.canShare || nav.canShare({ files: [file] })) {
        try {
          await nav.share({ files: [file], title: name })
          return 'shared'
        } catch (e) {
          // The person closed the sheet: that is a choice, not a failure.
          if ((e as { name?: string })?.name === 'AbortError') return 'cancelled'
          throw e
        }
      }
    }
  } catch { /* fall back to Safari below */ }
  ext(abs)
  return 'external'
}

let installed = false

/** Capture-phase click hook for every <a download> in the app. Idempotent;
 *  a no-op outside an iOS app. */
export function installAppDownloads(doc: Document = document): void {
  if (installed) return
  installed = true
  doc.addEventListener(
    'click',
    (ev) => {
      if (ev.defaultPrevented || ev.button !== 0) return
      if (!inIosApp()) return
      const a = downloadAnchor(ev.target)
      if (!a) return
      ev.preventDefault()
      void saveInApp(a.href, fileNameFor(a))
    },
    true,
  )
}
