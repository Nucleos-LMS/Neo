import { BrowserRouter } from 'react-router-dom'
import { InstallPrompt } from './components/InstallPrompt'
import { SetupChecklistCard } from './components/SetupChecklist'
import { PullToRefresh } from './components/PullToRefresh'
import { TabsProvider, useTabs, useTabShortcuts } from './lib/tabs'
import LinkLongPress from './components/LinkLongPress'
import { TabBar } from './components/TabBar'
import { TabSplit } from './components/TabSplit'
import { UpdateToast } from './components/UpdateToast'
import { AiPermissionPage } from './components/AiPermission'
import { OnboardingTour } from './components/OnboardingTour'
import { AppRoutes } from './AppRoutes'
import { useSwipeBack } from './lib/goBack'
import { useSwNavigate } from './lib/swNavigate'
import { ErrorBoundary } from './components/ErrorBoundary'
import { PinDockFrame } from './components/live/PinDock'
import { consumeStartRedirect, cacheHomepage } from './lib/homepage'
import { cacheShowThreadCost } from './lib/money'
import { getSettings } from './lib/api'
import { cacheThreadAlertsSetting } from './lib/threadAlerts'
import { cacheDictationAutoSend, cacheDictationKeepListening } from './lib/dictationAutoSend'
import { cacheVoiceMediaHooks } from './lib/voiceHooks'
import { cacheSentChime } from './lib/sentChime'
import { cacheCollapseReminders } from './lib/collapseReminders'
import { cacheRainbowRoad } from './lib/rainbowRoad'
import { FirstRunPage } from './pages/FirstRunPage'
import { GuestPage } from './pages/GuestPage'
import { CardPopoutPage } from './pages/CardPopoutPage'
import { parsePopoutPath } from './lib/cardDock'
import { BrowserWindowPage } from './pages/BrowserWindowPage'
import { isPaneWindowPath, parsePaneWindow } from './lib/browserPane'

/** Router base, derived from Vite's `base` ("/app" in production) so a
 *  side-by-side test build under /app/<name>/ routes correctly too. */
const APP_BASE = import.meta.env.BASE_URL.replace(/\/$/, '')

/** True when this app instance is rendered inside a ⌘L split pane (iframe): show
 *  the page alone — no tab strip, no nested split. */
/** The first-run wizard (/app/setup): nobody is signed in yet, so it renders
 *  with no chrome and makes no authenticated call (lib/api bounces a 401 to
 *  /login, which on a fresh instance has no one to sign in as). */
const FIRST_RUN =
  typeof window !== 'undefined' && /^\/app\/setup\/?$/.test(window.location.pathname)

/** Guest view (/app/guest#t=…): one shared task, read-only, for
 *  someone with no account. Same rule as FIRST_RUN — no chrome and no
 *  authenticated call, so lib/api's 401→/login bounce never fires. */
const GUEST =
  typeof window !== 'undefined' && /^\/app\/guest\/?$/.test(window.location.pathname)

/** A card popped out into its own window (/app/popout/<task>/<card>): the
 *  card alone — no tab strip, no dock, no start-page redirect. */
const POPOUT =
  typeof window !== 'undefined' ? parsePopoutPath(window.location.pathname) : null

/** The browser pane popped out into its own window (/app/browser):
 *  the pane alone, the same component the dock renders. */
const PANE_WINDOW = typeof window !== 'undefined' && isPaneWindowPath(window.location.pathname)

const EMBEDDED =
  typeof window !== 'undefined' &&
  new URLSearchParams(window.location.search).has('embed')

// Start-page preference: on the tab's first load of the bare app root, rewrite
// the URL to the user's chosen start page BEFORE the router mounts (no flash,
// no redirect component). Deep links, reloads, and split panes are untouched.
if (typeof window !== 'undefined' && !EMBEDDED && !FIRST_RUN && !GUEST && !POPOUT && !PANE_WINDOW) {
  const target = consumeStartRedirect(window.location.pathname, APP_BASE)
  if (target) window.history.replaceState(null, '', APP_BASE + target)
  // Refresh the cached preference from the server so a change made on another
  // device takes effect from the next load.
  void getSettings()
    .then(r => {
      cacheHomepage(r.settings.homepage)
      // Same one round trip refreshes the spend-badge preference, so a flip
      // made on another device takes effect from the next load.
      cacheShowThreadCost(r.settings.show_thread_cost)
      cacheThreadAlertsSetting(r.settings.handsfree_thread_alerts)
      cacheDictationAutoSend(r.settings.dictation_auto_send)
      cacheDictationKeepListening(r.settings.dictation_keep_listening)
      cacheVoiceMediaHooks(r.settings.voice_media_hooks)
      cacheSentChime(r.settings.sent_chime)
      cacheCollapseReminders(r.settings.collapse_reminders)
      cacheRainbowRoad(r.settings.rainbow_road)
    })
    .catch(() => {})
}

/** Single view vs. ⌘L split view. Inside TabsProvider so it can read tileMode.
 *  Wrapped in an ErrorBoundary (keyed on the mode) so a crash here can't blank
 *  the app — the tab strip stays alive to toggle back. */
function AppBody() {
  const { tileMode } = useTabs()
  useTabShortcuts() // always-mounted → ⌘L/Esc keep working even with no strip
  const split = tileMode && !EMBEDDED
  // Left-edge swipe → the previous page, on every page (split panes and
  // embedded frames have their parent's chrome, so they don't own it).
  useSwipeBack(!split && !EMBEDDED)
  return (
    <ErrorBoundary resetKey={split}>
      {split ? (
        <TabSplit />
      ) : (
        <PullToRefresh>
          <>
        <AppRoutes />
        <InstallPrompt />
        {!GUEST && !POPOUT && <SetupChecklistCard embedded={EMBEDDED} />}
      </>
        </PullToRefresh>
      )}
    </ErrorBoundary>
  )
}

/**
 * Production app shell. Served at <public_base_url>/app/ (router basename /app).
 *
 *   /app/                  → task list
 *   /app/tasks/:taskNumber → single-task chat detail
 *   /app/skills            → Neo's skill layer
 *   /app/integrations      → connected accounts / credential status
 */
export default function App() {
  if (FIRST_RUN) return <FirstRunPage />
  if (GUEST) return <GuestPage />
  if (PANE_WINDOW) return <BrowserWindowPage params={parsePaneWindow()} />
  if (POPOUT) {
    // Cards use router Links (thread chips, "open task"), so they need one.
    return (
      <BrowserRouter basename={APP_BASE}>
        <CardPopoutPage task={POPOUT.task} cardId={POPOUT.cardId} />
      </BrowserRouter>
    )
  }
  return (
    <BrowserRouter basename={APP_BASE}>
      <TabsProvider>
        <AppChrome />
      </TabsProvider>
    </BrowserRouter>
  )
}

/** Renders the strip (hidden in split view + embedded panes) + the body. */
function AppChrome() {
  const { tileMode } = useTabs()
  // A tapped notification routes THIS window, never a second copy.
  useSwNavigate(APP_BASE)
  return (
    <>
      {!EMBEDDED && !tileMode && <TabBar />}
      {/* The pin dock frame wraps the whole body for layout, but it only
          renders pin chrome inside a task thread, scoped to that thread's
          pins (per-thread pinning — the owner); embedded split
          panes get no dock of their own. */}
      {EMBEDDED ? (
        <AppBody />
      ) : (
        <PinDockFrame>
          <AppBody />
        </PinDockFrame>
      )}
      {/* Deploy-awareness: long-lived windows get a refresh prompt instead of
          silently running stale code (embedded split panes reload with the
          parent, so they don't need their own toast). */}
      {/* Long-press any link -> "Open in new Neo tab" (also inside split
          panes, which hand the open to the parent window's tabs). */}
      <LinkLongPress />
      {!EMBEDDED && <UpdateToast />}
      {/* First-login guided tour (Home → Tasks → Skills → Connections). */}
      {!EMBEDDED && <OnboardingTour />}
      {/* Asks before anything goes to an outside AI company; covers the tour. */}
      {!EMBEDDED && <AiPermissionPage />}
    </>
  )
}
