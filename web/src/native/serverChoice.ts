/**
 * "Use a different server" on the iOS app's sign-in page.
 *
 * Why: Apple's TestFlight reviewer must sign in to a throwaway demo instance,
 * never to the production one the shell wraps. The native build lists the
 * extra instances in NEO_ALT_BASE_URLS (Codemagic env, comma list). There is NO free-text
 * field, so the picker offers ONLY the hosts that list names.
 *
 * Transport: the shell has no other channel to the remote page, so
 * capacitor.config.ts appends `NeoServers/<home>+<alt>+<alt>` to the WebView
 * user agent (after the NeoApp-iOS marker). Hosts are re-validated here:
 * a bare DNS name, https only, no port, path or userinfo. The same hosts go
 * into allowNavigation, so the WebView refuses anything else in-app anyway.
 *
 * Choice: remembered in localStorage on the HOME origin; the next launch
 * (which always opens home) goes straight to the remembered server's sign-in.
 * Every other server shows "Back to <home>", which lands on
 * <home>/login?server=default and forgets the choice.
 *
 * Self-contained (no @capacitor/core): it is bundled into /app/native-auth.js,
 * which login.html loads only inside the iOS app.
 */

export const STORAGE_KEY = 'neo.serverChoice'
export const RESET_PARAM = 'server'
export const RESET_VALUE = 'default'
const UA_TOKEN = /(?:^|\s)NeoServers\/(\S+)/
// Lowercase DNS name with at least one dot; labels 1-63, no leading/trailing hyphen.
const HOST_RE = /^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$/

export interface Servers {
  home: string
  alts: string[]
}

export function validHost(h: string | null | undefined): string | null {
  const v = (h || '').trim().toLowerCase()
  return HOST_RE.test(v) ? v : null
}

/** The allowlist the native build put in the user agent, or null (web, desktop, a build without one). */
export function parseServers(ua: string | null | undefined): Servers | null {
  const m = UA_TOKEN.exec(ua || '')
  if (!m) return null
  const parts = m[1].split('+')
  const home = validHost(parts[0])
  if (!home) return null
  const alts: string[] = []
  for (const p of parts.slice(1)) {
    const h = validHost(p)
    if (h && h !== home && !alts.includes(h)) alts.push(h)
  }
  return alts.length ? { home, alts } : null
}

export function loginUrl(host: string, reset = false): string {
  return `https://${host}/login${reset ? `?${RESET_PARAM}=${RESET_VALUE}` : ''}`
}

/** Where the home page should send the app on load, or null to stay. Only a
 *  host that is STILL on the allowlist counts; a stale value is ignored. */
export function rememberedTarget(s: Servers, currentHost: string, stored: string | null,
  search: string): string | null {
  if (currentHost !== s.home) return null
  if (new URLSearchParams(search).get(RESET_PARAM) === RESET_VALUE) return null
  const h = validHost(stored)
  return h && s.alts.includes(h) ? h : null
}

/** The servers the picker offers from this page: every allowed alt but the current one. */
export function choices(s: Servers, currentHost: string): string[] {
  return s.alts.filter((h) => h !== currentHost)
}

function safeStorage(win: Window): Storage | null {
  try { return win.localStorage } catch { return null }
}

/** Wire the picker into the server-rendered /login page. No-op without an allowlist. */
export function installServerChoice(win: Window = window): void {
  const s = parseServers(win.navigator.userAgent)
  if (!s) return
  const doc = win.document
  const here = win.location.hostname.toLowerCase()
  const store = safeStorage(win)
  if (here === s.home) {
    if (new URLSearchParams(win.location.search).get(RESET_PARAM) === RESET_VALUE) {
      store?.removeItem(STORAGE_KEY)
    }
    const go = rememberedTarget(s, here, store?.getItem(STORAGE_KEY) ?? null, win.location.search)
    if (go) {
      win.location.replace(loginUrl(go))
      return
    }
  }
  const main = doc.querySelector('main') || doc.body
  const box = doc.createElement('div')
  box.className = 'server-choice'
  box.setAttribute('data-testid', 'server-choice')
  box.style.cssText = 'margin-top:18px;text-align:center;font-size:14px'
  if (here !== s.home) {
    const back = doc.createElement('a')
    back.href = loginUrl(s.home, true)
    back.textContent = `Back to ${s.home}`
    back.setAttribute('data-testid', 'server-back')
    back.style.cssText = 'display:block;color:inherit;margin-bottom:8px;text-decoration:underline'
    box.appendChild(back)
  }
  const list = choices(s, here)
  if (list.length) {
    const toggle = doc.createElement('button')
    toggle.type = 'button'
    toggle.textContent = 'Use a different server'
    toggle.setAttribute('data-testid', 'server-toggle')
    toggle.style.cssText = 'background:none;border:0;color:inherit;text-decoration:underline;cursor:pointer;font:inherit'
    const ul = doc.createElement('ul')
    ul.hidden = true
    ul.setAttribute('data-testid', 'server-list')
    ul.style.cssText = 'list-style:none;padding:0;margin:10px 0 0'
    for (const h of list) {
      const li = doc.createElement('li')
      const a = doc.createElement('a')
      a.href = loginUrl(h)
      a.textContent = h                       // textContent: never parsed as HTML
      a.style.cssText = 'display:inline-block;color:inherit;padding:8px 12px;margin:3px;border:1px solid currentColor;border-radius:10px;text-decoration:none'
      a.addEventListener('click', () => {
        if (here === s.home) store?.setItem(STORAGE_KEY, h)
      })
      li.appendChild(a)
      ul.appendChild(li)
    }
    toggle.addEventListener('click', () => { ul.hidden = !ul.hidden })
    box.appendChild(toggle)
    box.appendChild(ul)
  }
  main.appendChild(box)
}
