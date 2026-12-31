/**
 * Native OAuth sign-in for the iOS app (Apple M1b).
 *
 * Google refuses OAuth inside an embedded WebView, and the Capacitor shell
 * sends any off-host page (accounts.google.com, login.microsoftonline.com) to
 * Safari-the-app, whose cookies the app never sees. So on iOS ONLY, a tap on a
 * Google / Microsoft sign-in link runs the provider in the system auth sheet
 * (ASWebAuthenticationSession, plugin ../../native-auth-session) and the
 * signed-in session is handed back to this WebView:
 *
 *   POST /auth/native/begin            -> nonce (on THIS WebView's session)
 *                                         and the scheme this attempt answers on
 *   sheet: /auth/<p>/native-start?n=.. -> <scheme>://auth/complete?code=..
 *   GET  /auth/native/redeem?code=..   -> signed in here (server checks nonce)
 *
 * An app that is signed for an https address answers there instead, which iOS
 * lets no other app do: <address>#code=.. An app or an iPhone without one, or
 * an iPhone that refuses it, goes by the scheme, if this Neo still allows that.
 *
 * Protocol + threat model: neo/web/native_auth.py. Everywhere else (web,
 * desktop, Android, the PWA) nothing here runs and links behave as before.
 *
 * CONNECTING any other service takes one shared path (neo/web/native_return.py):
 * the app asks for the start page itself, the sheet shows the service, and the
 * service's answer comes back as <scheme>://auth/complete?return=<callback path>,
 * which is then opened here, in the session that started it.
 *
 * Self-contained on purpose: no @capacitor/core import. It runs both in the
 * SPA and on the server-rendered /login page (built as /app/native-auth.js by
 * vite.config.ts), where the Capacitor bridge is injected as window.Capacitor.
 */

export type NativeProvider = 'google' | 'microsoft'

export interface AuthSessionPlugin {
  start(options: { url: string; callbackScheme?: string; callbackUrl?: string }): Promise<{ url: string }>
  /** The https address this app is signed for. Older apps do not have this. */
  returnAddress?(): Promise<{ url?: string }>
}

interface CapacitorGlobal {
  getPlatform?: () => string
  isPluginAvailable?: (name: string) => boolean
  Plugins?: Record<string, unknown>
}

/** The server makes a new scheme for every attempt, so no other app can be
 *  waiting on it. A fixed one such as neo:// is never accepted. */
const SCHEME = /^neo-[0-9a-f]{40}$/
const HEADERS = { 'X-Neo-App-Return': '1' }
/** The plugin's code when iOS will not wait at the app's https address. */
const UNAVAILABLE = 'return_unavailable'

/** The answer's parameters: at `target` (this attempt's scheme, or the app's
 *  https address), from THIS server. */
function answerOf(url: string | null | undefined, target: string, origin: string): URLSearchParams | null {
  let u: URL
  try { u = new URL(url || '') } catch { return null }
  let said = u.searchParams
  if (target.startsWith('https://')) {
    if (u.origin + u.pathname !== target || u.search) return null
    said = new URLSearchParams(u.hash.slice(1))
  // <scheme>://auth/complete parses as host "auth", path "/complete".
  } else if (u.protocol !== `${target}:` || u.host !== 'auth' || u.pathname !== '/complete') return null
  const from = said.getAll('iss')
  return from.length === 1 && from[0] === origin ? said : null
}

interface Asked { callback_scheme?: string; callback_url?: string; error?: string }

/** Where the server says this attempt's answer comes: exactly the address the
 *  app gave, or a scheme made for this attempt. Else null. */
function targetOf(a: Asked, address: string): string | null {
  if (a.callback_url) return address && a.callback_url === address ? address : null
  return a.callback_scheme && SCHEME.test(a.callback_scheme) ? a.callback_scheme : null
}

const waitFor = (target: string) => (target.startsWith('https://') ? { callbackUrl: target } : { callbackScheme: target })

async function returnAddress(plugin: AuthSessionPlugin): Promise<string> {
  try { return (typeof plugin.returnAddress === 'function' && (await plugin.returnAddress())?.url) || '' } catch { return '' }
}

const headersFor = (address: string): Record<string, string> =>
  (address ? { ...HEADERS, 'X-Neo-App-Return-To': address } : HEADERS)

/** This Neo only takes answers at the app's own https address, and this app or
 *  this iPhone has none. */
const TOO_OLD = 'app_too_old'
/** An app that has an address was refused for the address, not for its age. */
const refusedText = (address: string, instead: string) => (address
  ? `This Neo does not accept this copy of the Neo app. Ask the person who runs it, or ${instead}.`
  : `This Neo needs the newest Neo app on iOS 17.4 or later for this. Update the app and iOS, or ${instead}.`)
/** ... it has one, but iOS would not use it (just installed, or no network then). */
const NOT_READY_TEXT = 'iOS could not confirm the Neo app yet. Check the connection, wait a few minutes and try again. '
  + 'If it stays this way, install the Neo app again.'

const PROVIDER_PATH = /^\/auth\/(google|microsoft)\/login\/?$/

/** The provider a link signs in with, when (and only when) it should go native:
 *  platform ios, same origin, /auth/google|microsoft/login. Else null. */
export function nativeAuthProvider(platform: string | null | undefined, href: string | null | undefined,
  origin: string): NativeProvider | null {
  if (platform !== 'ios' || !href) return null
  let u: URL
  try { u = new URL(href, origin) } catch { return null }
  if (u.origin !== origin) return null
  const m = PROVIDER_PATH.exec(u.pathname)
  return m ? (m[1] as NativeProvider) : null
}

const CONNECT_PATH = /^\/auth\/[^/]+\/(start|connect\/[^/]+)\/?$/

/** The start address when a link connects a service through its own sign-in
 *  page and should go through the sheet (iOS, same origin). Else null. */
export function nativeConnectUrl(platform: string | null | undefined, href: string | null | undefined,
  origin: string): string | null {
  if (platform !== 'ios' || !href) return null
  let u: URL
  try { u = new URL(href, origin) } catch { return null }
  return u.origin === origin && CONNECT_PATH.test(u.pathname) ? u.href : null
}

/** The callback address to open here, from the sheet's answer. Only an answer
 *  that names THIS server, and only a sign-in callback on it. */
export function callbackReturn(url: string | null | undefined, target: string, origin: string): string | null {
  let back: URL
  try { back = new URL(answerOf(url, target, origin)?.get('return') || '', origin) } catch { return null }
  return back.origin === origin && /\/callback\/?$/.test(back.pathname) ? back.href : null
}

/** The one-time code from the sheet's callback URL, or null. */
export function callbackCode(url: string | null | undefined, target: string, origin: string): string | null {
  return answerOf(url, target, origin)?.get('code') || null
}

export interface SignInDeps {
  plugin: AuthSessionPlugin
  origin: string
  fetch: typeof fetch
  navigate: (url: string) => void
  log?: (ev: string, data: Record<string, unknown>) => void
  /** Tell the person why this cannot work here. */
  say?: (text: string) => void
}

/** `refused`: the person was told why, and stays where they are. */
export type SignInResult = 'redeemed' | 'cancelled' | 'failed' | 'refused'

/** Run one native sign-in. Never throws. */
export async function runNativeSignIn(provider: NativeProvider, deps: SignInDeps): Promise<SignInResult> {
  const address = await returnAddress(deps.plugin)
  const r = await signInOnce(provider, deps, address, false)
  return r === 'unavailable' ? await signInOnce(provider, deps, '', true) as SignInResult : r
}

/** `unavailable`: iOS would not wait at `address`. Only then is the scheme tried. */
async function signInOnce(provider: NativeProvider, deps: SignInDeps, address: string,
  again: boolean): Promise<SignInResult | 'unavailable'> {
  const log = deps.log ?? (() => {})
  try {
    const r = await deps.fetch(`${deps.origin}/auth/native/begin`, {
      method: 'POST', credentials: 'same-origin', headers: { Accept: 'application/json', ...headersFor(address) },
    })
    if (r.status === 409 && ((await r.json().catch(() => null)) as Asked | null)?.error === TOO_OLD) {
      deps.say?.(again ? NOT_READY_TEXT : refusedText(address, 'use another way to sign in'))
      return 'refused'
    }
    if (!r.ok) { log('native_auth', { op: 'begin', status: r.status }); return 'failed' }
    const begun = (await r.json()) as Asked & { nonce?: string }
    const nonce = begun.nonce
    const target = targetOf(begun, address)
    if (!nonce || !target) { log('native_auth', { op: 'begin', error: 'bad answer' }); return 'failed' }
    const start = `${deps.origin}/auth/${provider}/native-start?n=${encodeURIComponent(nonce)}`
    let res: { url: string }
    try {
      res = await deps.plugin.start({ url: start, ...waitFor(target) })
    } catch (e) {
      const msg = String((e as { code?: string; message?: string })?.code ?? (e as Error)?.message ?? e)
      log('native_auth', { op: 'sheet', error: msg })
      if (address && msg === UNAVAILABLE) return 'unavailable'
      return /cancel/i.test(msg) ? 'cancelled' : 'failed'
    }
    const code = callbackCode(res?.url, target, deps.origin)
    if (!code) { log('native_auth', { op: 'callback', error: 'no code' }); return 'failed' }
    deps.navigate(`${deps.origin}/auth/native/redeem?code=${encodeURIComponent(code)}`)
    return 'redeemed'
  } catch (e) {
    log('native_auth', { op: 'run', error: String((e as Error)?.message ?? e) })
    return 'failed'
  }
}

/** `ok`, `slug` and `message` come with `done`. */
export type ConnectResult = {
  status: 'done' | 'cancelled' | 'failed' | 'left'; ok?: boolean; slug?: string; message?: string
}

/** Connect one service. Never throws. `left`: the start page had something to
 *  say (a refusal, a missing setup step), so the app is showing that page. */
export async function runNativeConnect(start: string, deps: SignInDeps): Promise<ConnectResult> {
  const address = await returnAddress(deps.plugin)
  return await connectOnce(start, deps, address, false) ?? await connectOnce(start, deps, '', true) ?? { status: 'failed' }
}

/** null: iOS would not wait at `address`. */
async function connectOnce(start: string, deps: SignInDeps, address: string, again: boolean): Promise<ConnectResult | null> {
  const log = deps.log ?? (() => {})
  try {
    const r = await deps.fetch(start, {
      credentials: 'same-origin', headers: { Accept: 'application/json, text/html', ...headersFor(address) },
    })
    const isJson = (r.headers.get('content-type') || '').includes('application/json')
    const begun = isJson && (r.ok || r.status === 409) ? ((await r.json()) as Asked & { url?: string }) : {}
    if (r.status === 409 && begun.error === TOO_OLD) {
      deps.say?.(again ? NOT_READY_TEXT : refusedText(address, 'connect the service in a browser'))
      return { status: 'cancelled' }
    }
    const to = r.ok ? begun.url : ''
    if (!to) { deps.navigate(start); return { status: 'left' } }
    const service = new URL(to, deps.origin)
    if (service.origin === deps.origin) { deps.navigate(service.href); return { status: 'left' } }
    const target = targetOf(begun, address)
    if (!target) { log('native_connect', { op: 'start', error: 'bad answer' }); return { status: 'failed' } }
    let res: { url: string }
    try {
      res = await deps.plugin.start({ url: service.href, ...waitFor(target) })
    } catch (e) {
      const msg = String((e as { code?: string; message?: string })?.code ?? (e as Error)?.message ?? e)
      log('native_connect', { op: 'sheet', error: msg })
      if (address && msg === UNAVAILABLE) return null
      return { status: /cancel/i.test(msg) ? 'cancelled' : 'failed' }
    }
    const back = callbackReturn(res?.url, target, deps.origin)
    if (!back) { log('native_connect', { op: 'callback', error: 'no return address' }); return { status: 'failed' } }
    // Fetched, not opened: the page the person started from stays, and hears
    // the result the way it hears a sign-in window's.
    const done = await deps.fetch(back, { credentials: 'same-origin', headers: { Accept: 'text/html' } })
    const doc = new DOMParser().parseFromString(await done.text(), 'text/html')
    const root = doc.querySelector<HTMLElement>('[data-finish-root]')
    const text = (q: string) => (root?.querySelector(q)?.textContent || '').replace(/\s+/g, ' ').trim()
    return {
      status: 'done', slug: root?.dataset.slug || '',
      ok: root ? root.dataset.ok === '1' : done.ok,
      message: [text('.finish-heading'), text('.finish-body')].filter(Boolean).join('\n'),
    }
  } catch (e) {
    log('native_connect', { op: 'run', error: String((e as Error)?.message ?? e) })
    return { status: 'failed' }
  }
}

function capacitor(win: Window): CapacitorGlobal | null {
  return ((win as unknown as { Capacitor?: CapacitorGlobal }).Capacitor) ?? null
}

/** The native plugin, only on iOS with the plugin registered. */
export function iosAuthPlugin(win: Window): AuthSessionPlugin | null {
  const cap = capacitor(win)
  if (!cap || cap.getPlatform?.() !== 'ios') return null
  if (cap.isPluginAvailable && !cap.isPluginAvailable('NeoAuthSession')) return null
  const p = cap.Plugins?.NeoAuthSession as AuthSessionPlugin | undefined
  return p && typeof p.start === 'function' ? p : null
}

/** Route Google / Microsoft sign-in link taps through the native sheet.
 *  Returns false (and changes nothing) anywhere but the iOS app. */
export function installNativeSignIn(win: Window = window): boolean {
  const plugin = iosAuthPlugin(win)
  if (!plugin) return false
  const doc = win.document
  if ((doc.documentElement as HTMLElement).dataset.neoNativeAuth === '1') return true
  ;(doc.documentElement as HTMLElement).dataset.neoNativeAuth = '1'
  let busy = false
  const deps: SignInDeps = {
    plugin, origin: win.location.origin, fetch: win.fetch.bind(win),
    navigate: (u) => win.location.assign(u),
    log: (e, d) => console.info(e, d),
    say: (t) => win.alert(t),
  }
  const platform = () => capacitor(win)?.getPlatform?.()

  // Connect screens open a sign-in WINDOW and wait for its message or for it to
  // close. The sheet stands in for that window.
  const connect = (url: string, connected?: () => void): Window => {
    const sheet = { closed: false, close() {}, focus() {} }
    if (busy) { sheet.closed = true; return sheet as unknown as Window }
    busy = true
    void runNativeConnect(url, deps).then((r) => {
      busy = false
      sheet.closed = true
      if (r.status === 'left' || r.status === 'cancelled') return
      if (r.status === 'failed') { win.alert('The sign-in did not come back to Neo. Try again.'); return }
      if (!r.ok) win.alert(r.message || 'The connection did not finish. Try again.')
      win.postMessage({ type: 'echo-connect-done', slug: r.slug, ok: r.ok }, win.location.origin)
      if (r.ok) connected?.()
    })
    return sheet as unknown as Window
  }
  const open = win.open.bind(win)
  win.open = (url?: string | URL, target?: string, features?: string) => {
    const to = nativeConnectUrl(platform(), url ? String(url) : null, win.location.origin)
    return to ? connect(to) : open(url, target, features)
  }

  doc.addEventListener('click', (ev) => {
    if (ev.defaultPrevented || ev.button !== 0) return
    const a = (ev.target as Element | null)?.closest?.('a[href]') as HTMLAnchorElement | null
    if (!a) return
    const service = nativeConnectUrl(platform(), a.getAttribute('href'), win.location.origin)
    if (service) {
      ev.preventDefault()
      // A plain link has no screen waiting for the answer: show the new state.
      connect(service, () => win.location.reload())
      return
    }
    const provider = nativeAuthProvider(platform(), a.getAttribute('href'), win.location.origin)
    if (!provider) return
    ev.preventDefault()
    if (busy) return
    busy = true
    void runNativeSignIn(provider, deps).then((r) => {
      busy = false
      // A real failure (not a user cancel): fall back to the page's own link.
      if (r === 'failed') win.location.assign(`${win.location.origin}/login?manual=1`)
    })
  }, true)
  return true
}
