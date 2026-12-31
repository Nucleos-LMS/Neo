import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './styles/index.css'
import App from './App.tsx'
import { initTheme } from './lib/theme'
import { initAppViewport } from './lib/appViewport'
import { initVisibleArea } from './lib/visibleArea'
import { installNativeSignIn } from './native/nativeAuth'
import { installAppDownloads } from './lib/appDownload'

// Apply the saved light/dark choice before first render (no-op when the user
// is on "system", which the CSS media query already handles).
initTheme()
// iOS home-screen app: pin the app's height to the true screen bottom.
initAppViewport()
initVisibleArea()

// Neo Desktop (Electron, macOS): the shell window is frameless
// (titleBarStyle hiddenInset) so the PWA's own chrome runs to the very top —
// no foreign gray title bar band. The app compensates with a slim draggable
// strip (see index.css `html.electron-mac`) so the traffic lights have a
// home and the window can still be moved. Class must land before first paint.
if (/Electron/i.test(navigator.userAgent) && /Mac/i.test(navigator.platform)) {
  document.documentElement.classList.add('electron-mac')
  const bar = document.createElement('div')
  bar.id = 'electron-titlebar'
  document.body.prepend(bar)
}

// iOS shell only, and OFF unless the web build sets VITE_NEO_APNS=1 (no APNs
// key exists yet): see src/native/NeoNativePush.ts. The Web Push path below
// is unchanged.
void import('./native/NeoNativePush').then((m) => m.initNativePush()).catch(() => {})
// iOS app only: Google / Microsoft sign-in links open the native auth sheet
// (ASWebAuthenticationSession). A no-op everywhere else: src/native/nativeAuth.ts.
try { installNativeSignIn() } catch { /* never block render */ }
// iOS app only: a Download link goes to the share sheet instead of
// navigating the app to the file with no way back.
try { installAppDownloads() } catch { /* never block render */ }

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
)

// --- PWA: service worker + best-effort push subscription ----------------
// The SW is served by the Jinja backend at the origin root (GET /sw.js)
// with `Service-Worker-Allowed: /`, so it can claim whole-origin scope
// even though this React app is mounted at /app/. We register with
// scope:'/' to match. Everything here is non-blocking and guarded: a
// failure must never affect app render (which already happened above).
if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker
      .register('/sw.js', { scope: '/' })
      .then((reg) => {
        // Best-effort Web Push subscription. Skipped silently if the
        // browser lacks PushManager, permission isn't already granted,
        // or any step throws — we never prompt or block here.
        void subscribeToPushBestEffort(reg)
      })
      .catch(() => {
        /* SW registration failed — app still works without offline/push. */
      })
  })
}

async function subscribeToPushBestEffort(
  _reg: ServiceWorkerRegistration,
): Promise<void> {
  // Don't prompt: only proceed if notifications are already allowed. This
  // used to subscribe WITHOUT the server's VAPID key, which Chrome rejects,
  // so a fresh install that already had permission never got a
  // subscription and no notification ever arrived.
  if (typeof Notification === 'undefined' || Notification.permission !== 'granted') return
  const { enablePush } = await import('./lib/push')
  await enablePush()
}
