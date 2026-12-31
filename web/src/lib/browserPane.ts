import { useSyncExternalStore } from 'react'
import { openDock } from './cardDock'
import { pinBrowserPane } from '../hooks/usePins'
import { classifyHref } from './linkTarget'
import { ownOrigins } from './ownOrigins'

/**
 * THE BROWSER PANE: a clicked link opens in a browser in the right pane that
 * Neo can also drive, so the person and Neo can work in it together. It uses
 * the same right pane that pinned cards use, so on mobile it is openable and
 * collapsible.
 *
 * One pane per window, bound to the thread it was opened from. The pin dock
 * (PinDock.tsx) renders it at the TOP of the dock while that thread is open;
 * collapsing the dock keeps the session state here, so the header button
 * re-opens the same page.
 */
export type BrowserPaneState = {
  task: number
  url: string
  nonce: number
  /** 'web' (a link) or a CONNECT_CARD sign-in platform: then the pane IS that
   *  card's session (same server key, same engine, same device choice). */
  platform?: string
  runtime?: string
  /** Connect-wizard session id riding the stream (so the card follows it). */
  cs?: string
  /** One shot: this open takes the live tab over from another window of the
   *  same session (a pop-in from the separate window). */
  takeover?: boolean
  /** Open on this home VM's tab (a `runtime: "home_vm"` pane card). */
  vm?: string
  /** One shot: attach to THIS thread tab — the one a worker is
   *  driving — on whatever browser it lives in, instead of Auto's pick. */
  tab?: string
  /** One shot: a link clicked in the thread opens in a NEW pane
   *  tab, never by navigating the tab Neo (or a job) is driving. */
  newTab?: boolean
} | null

/** The engine's plain-browsing platform name (browser_session.WEB_PLATFORM). */
export const WEB_PLATFORM = 'web'

const APP_BASE = (import.meta.env.BASE_URL || '/').replace(/\/$/, '')

let state: BrowserPaneState = null
const subs = new Set<() => void>()
const emit = () => subs.forEach(f => f())

export function getBrowserPane(): BrowserPaneState {
  return state
}

/** Open `url` in the right pane for `task` (and open the dock). */
export function openBrowserPane(
  task: number,
  url: string,
  opts: {
    platform?: string
    runtime?: string
    cs?: string
    takeover?: boolean
    vm?: string
    tab?: string
    newTab?: boolean
  } = {},
): void {
  const platform = opts.platform && opts.platform !== WEB_PLATFORM ? opts.platform : undefined
  state = {
    task: Number(task),
    url,
    nonce: Date.now(),
    ...(platform ? { platform } : {}),
    ...(opts.runtime ? { runtime: opts.runtime } : {}),
    ...(opts.cs ? { cs: opts.cs } : {}),
    ...(opts.takeover ? { takeover: true } : {}),
    ...(opts.vm ? { vm: opts.vm } : {}),
    ...(opts.tab ? { tab: opts.tab } : {}),
    ...(opts.newTab && !opts.tab ? { newTab: true } : {}),
  }
  emit()
  openDock()
  // Auto-pin, so a reload or Back can bring this browser back from the dock.
  // A sign-in pane opened by a connect card has no URL (the card itself is
  // the pinnable thing), so only a real page pins.
  if (url) void pinBrowserPane(Number(task), url, {
    ...(platform ? { platform } : {}),
    ...(opts.runtime ? { runtime: opts.runtime } : {}),
  })
}

/** The page a FRESH pane starts on when the human asks for a browser with no
 *  link (the idle header globe). The web engine refuses
 *  a session without an http(s) start URL (browser_session `_web_start_url`:
 *  "That link can't be opened here."), so the fresh pane opens on a search
 *  page the human can type into straight away. */
export const FRESH_PANE_URL = 'https://www.google.com/'

/** The idle header globe: a thread with no browser session still gets a way in. Opens a
 *  fresh pane exactly the way clicking an outside link does (one task's
 *  handlePaneLinkClick → openBrowserPane(task, url)), just with no link: the
 *  start page is FRESH_PANE_URL. If this window already shows the thread's
 *  pane, it only brings the dock back. */
export function openFreshThreadBrowser(task: number): void {
  const cur = getBrowserPane()
  if (cur && cur.task === Number(task)) {
    openDock()
    return
  }
  openBrowserPane(Number(task), FRESH_PANE_URL, { newTab: true })
}

/** The header Browser button / a pilot stop's "Open browser":
 *  show THIS thread's existing browser session. Already open in this window:
 *  just bring the dock back. Otherwise attach to the server's session (the
 *  bound tab / parked pane on whatever device it runs on) as a human tap —
 *  takeover, so it may pull the live tab from another window of the same
 *  person; never a new browser. */
export function openThreadBrowser(
  task: number,
  session: { url?: string | null; platform?: string | null; tab?: string | null } | null = null,
): void {
  const cur = getBrowserPane()
  // ONE BROWSER: the pane already open here is only
  // "the same session" when it is on the tab the worker is driving. Showing
  // the dock over a different tab (or a different device's browser) is how
  // the needs-you card opened something other than the page that needed him.
  const tab = session?.tab || ''
  if (cur && cur.task === Number(task) && (!tab || cur.tab === tab)) {
    openDock()
    return
  }
  openBrowserPane(Number(task), session?.url || '', {
    ...(session?.platform ? { platform: session.platform } : {}),
    ...(tab ? { tab } : {}),
    takeover: true,
  })
}

/** A Pane Pilot stop that needs the human (neo/web/routes/browser_session.py
 *  `_bg_pilot_wake_text`): "🧭 **Pane Pilot stopped** … Needs the human: …
 *  Page: <url> …". Returns the ask and the page, or null for any other
 *  message. A reminder-style "⏰ **Reminder:**" prefix is tolerated. */
export function parsePilotNeedsHuman(
  body: string | null | undefined,
): { ask: string; url: string; tab?: string } | null {
  if (!body) return null
  const m = body.match(/^\s*(?:⏰\s*\*\*Reminder:\*\*\s*)?🧭\s*\*\*Pane Pilot (?:stopped|finished)\*\*/)
  if (!m) return null
  const need = body.match(/Needs the human:\s*([\s\S]*?)(?:\s+(?:Error|Page|Tab):|\s+Look at the pane now|$)/)
  if (!need || !need[1].trim()) return null
  const page = body.match(/Page:\s*(https?:\/\/\S+?)(?=\s|$)/)
  // The tab the pilot was driving: the card opens THAT tab.
  const tab = body.match(/Tab:\s*([A-Za-z0-9_-]{4,128})(?=\s|$)/)
  return { ask: need[1].trim(), url: page ? page[1] : '', ...(tab ? { tab: tab[1] } : {}) }
}

export function closeBrowserPane(): void {
  state = null
  emit()
}

export function subscribeBrowserPane(f: () => void): () => void {
  subs.add(f)
  return () => {
    subs.delete(f)
  }
}

export function useBrowserPane(): BrowserPaneState {
  return useSyncExternalStore(subscribeBrowserPane, getBrowserPane, getBrowserPane)
}

/** The thread the current page shows, or null (works outside the router). */
export function currentThreadNumber(pathname = window.location.pathname): number | null {
  const m = pathname.match(/\/tasks\/(\d+)\/?$/)
  const n = m ? Number(m[1]) : NaN
  return Number.isFinite(n) && n > 0 ? n : null
}

/** Which links open in the pane: plain http(s) to some OTHER site. Neo's own
 *  pages and attachments keep opening normally (the pane is a remote browser,
 *  which is not signed in to Neo). "Own" includes the instance's public base
 *  URL and legacy hosts (lib/ownOrigins.ts), not just this page's origin. */
export function paneableHref(href: string | undefined | null): string | null {
  if (!href) return null
  let u: URL
  try {
    u = new URL(href, window.location.href)
  } catch {
    return null
  }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return null
  if (ownOrigins().includes(u.origin)) return null
  return u.href
}

/** Click handler for a link in a message (Markdown.tsx):
 *  - a page of THIS app (current origin, public base URL or a legacy host,
 *    under the app base) navigates in-app via `navigate` — no new tab, no
 *    pane, no separate browser in the iOS shell;
 *  - an outside link opens the pane, as handlePaneLinkClick always did;
 *  - a same-origin /api/ file keeps the browser default (new tab);
 *  - cmd/ctrl/shift/alt/middle-click keeps the browser default for all. */
export function handleMessageLinkClick(
  e: React.MouseEvent,
  href: string | undefined,
  navigate: (path: string) => void,
  base: string = APP_BASE,
): void {
  if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
  const t = classifyHref(href, ownOrigins(), base)
  if (t?.kind === 'app') {
    e.preventDefault()
    navigate(t.path)
    return
  }
  handlePaneLinkClick(e, href)
}

/** Click handler for a message link: plain left-click inside a thread opens
 *  the pane; cmd/ctrl/shift/middle-click keep the browser's new-tab default. */
export function handlePaneLinkClick(e: React.MouseEvent, href: string | undefined): void {
  if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
  if (!paneTabTarget(href)) return
  e.preventDefault()
  // ALWAYS a new tab: navigating the pane's current tab could destroy a
  // signed-in session the agent is using there.
  openLinkInNewPaneTab(href)
}

/** Where "Open in new Neo tab" on an OUTSIDE link goes: the http(s) URL and
 *  the thread whose right-pane browser opens it, or null when there is no
 *  pane to open it in (a Neo link, or a page that is not a thread). */
export function paneTabTarget(
  href: string | undefined | null,
  pathname = window.location.pathname,
): { task: number; url: string } | null {
  const url = paneableHref(href)
  const task = currentThreadNumber(pathname)
  return url && task ? { task, url } : null
}

/** Open an outside link in a NEW tab of the thread's right-pane browser, the
 *  same path a plain tap takes (handlePaneLinkClick), never by navigating the
 *  tab Neo is driving. False when there is no pane for it (see paneTabTarget). */
export function openLinkInNewPaneTab(href: string | undefined | null): boolean {
  const t = paneTabTarget(href)
  if (!t) return false
  openBrowserPane(t.task, t.url, { newTab: true })
  return true
}

/* ------------------------------------------------------------------------
 * ONE COMPONENT, TWO PLACES: the right pane and
 * the connect card's sign-in window are the same BrowserPane. "Pop out" moves
 * it into its own window (the SPA route /app/browser, never the legacy
 * /browser-session page); "Dock to side" moves it back. Both ends reattach to
 * the SAME server session with takeover=1, so the live tab, its page and any
 * typed text come along.
 * --------------------------------------------------------------------- */

/** Parse a sign-in stream URL (`/browser-session/<platform>?cs=&runtime=`)
 *  as the connect routes hand it out; null when it is not one. */
export function parseSigninStream(
  href: string,
): { platform: string; cs: string; runtime: string } | null {
  let u: URL
  try {
    u = new URL(href, window.location.origin)
  } catch {
    return null
  }
  if (u.origin !== window.location.origin) return null
  const m = u.pathname.match(/^\/browser-session\/([A-Za-z0-9_-]+)\/?$/)
  if (!m || m[1] === WEB_PLATFORM) return null
  return {
    platform: m[1],
    cs: u.searchParams.get('cs') || '',
    runtime: u.searchParams.get('runtime') || '',
  }
}

/** What a popped-out window shows: everything BrowserPane needs. */
export type PaneWindowParams = {
  task: number
  platform: string
  url: string
  runtime: string
  cs: string
}

/** The pop-out window URL: the SPA's own /app/browser route. */
export function paneWindowUrl(
  p: { task: number; platform?: string; url?: string; runtime?: string; cs?: string },
  currentUrl = '',
): string {
  const platform = p.platform || WEB_PLATFORM
  const qs = new URLSearchParams()
  if (p.task) qs.set('task', String(p.task))
  qs.set('platform', platform)
  if (p.runtime && p.runtime !== 'auto') qs.set('runtime', p.runtime)
  if (p.cs) qs.set('cs', p.cs)
  if (platform === WEB_PLATFORM) qs.set('url', currentUrl || p.url || '')
  return `${APP_BASE}/browser?${qs.toString()}`
}

/** True on the pop-out route. */
export function isPaneWindowPath(pathname = window.location.pathname): boolean {
  return /\/browser\/?$/.test(pathname) && pathname.startsWith(`${APP_BASE}/`)
}

/** Read the pop-out window's query; null when it can't show anything. */
export function parsePaneWindow(search = window.location.search): PaneWindowParams | null {
  const q = new URLSearchParams(search)
  const platform = q.get('platform') || WEB_PLATFORM
  if (!/^[A-Za-z0-9_-]+$/.test(platform)) return null
  const task = Number(q.get('task') || 0)
  const url = platform === WEB_PLATFORM ? paneableHref(q.get('url')) || '' : ''
  if (platform === WEB_PLATFORM && (!url || !(task > 0))) return null
  return {
    task: task > 0 ? task : 0,
    platform,
    url,
    runtime: (q.get('runtime') || 'auto').slice(0, 80),
    cs: (q.get('cs') || '').slice(0, 64),
  }
}

/** Open the pop-out window. Must run inside the tap (popup blockers). */
export function openPaneWindow(href: string, name: string, pre?: Window | null): Window | null {
  const w = pre ?? window.open(href, name, 'width=760,height=900')
  if (!w) return null
  if (pre) w.location.href = href
  try {
    w.focus()
  } catch {
    /* focus can be refused; the window still opened */
  }
  return w
}

/** Pop the docked pane out into its own window. The docked pane closes (it
 *  does NOT tear the browser down: the server parks the tab and the window
 *  takes it over). Returns null when the popup was blocked — then the pane
 *  stays where it is. */
export function popOutPane(currentUrl = ''): Window | null {
  const p = state
  if (!p) return null
  const w = openPaneWindow(
    paneWindowUrl(p, currentUrl),
    `neo-browser-${p.task}-${p.platform || WEB_PLATFORM}`,
  )
  if (!w) return null
  closeBrowserPane()
  return w
}

/** "Dock to side" from the separate window: posted on this channel, and to
 *  the opener as a fallback. */
export const PANE_CHANNEL = 'neo-browser-pane'
export type PanePopInMessage = {
  type: 'pane-pop-in'
  task: number
  platform: string
  url?: string
  cs?: string
  runtime?: string
}

export function announcePanePopIn(m: Omit<PanePopInMessage, 'type'>): void {
  const msg: PanePopInMessage = { type: 'pane-pop-in', ...m }
  try {
    if (typeof BroadcastChannel !== 'undefined') {
      const bc = new BroadcastChannel(PANE_CHANNEL)
      bc.postMessage(msg)
      bc.close()
    }
  } catch {
    /* no channel: the opener fallback below still runs */
  }
  try {
    window.opener?.postMessage(msg, window.location.origin)
  } catch {
    /* opener gone */
  }
}

/** Reopen the pane for a pop-in. Only the window SHOWING that thread acts,
 *  so two open Neo tabs don't both grab the session. */
export function acceptPanePopIn(m: unknown, here = currentThreadNumber()): boolean {
  const d = m as PanePopInMessage | null
  if (!d || d.type !== 'pane-pop-in') return false
  const task = Number(d.task)
  if (!(task > 0) || task !== here) return false
  const platform = String(d.platform || '')
  if (!/^[A-Za-z0-9_-]+$/.test(platform)) return false
  if (platform === WEB_PLATFORM) {
    const url = paneableHref(d.url)
    if (!url) return false
    openBrowserPane(task, url, { runtime: d.runtime, takeover: true })
  } else {
    openBrowserPane(task, '', { platform, cs: d.cs, runtime: d.runtime, takeover: true })
  }
  return true
}

/** Listen for pop-ins (mounted once per window by the pin dock). */
export function onPanePopIn(): () => void {
  let bc: BroadcastChannel | null = null
  try {
    bc = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel(PANE_CHANNEL)
  } catch {
    bc = null
  }
  if (bc) bc.onmessage = e => void acceptPanePopIn(e.data)
  const onMsg = (e: MessageEvent) => {
    // With a channel the message already arrived there; the opener post is
    // only the fallback, so it must not open the pane a second time.
    if (!bc && e.origin === window.location.origin) acceptPanePopIn(e.data)
  }
  window.addEventListener('message', onMsg)
  return () => {
    bc?.close()
    window.removeEventListener('message', onMsg)
  }
}
