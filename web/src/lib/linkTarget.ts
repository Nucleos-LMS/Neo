/**
 * What a long-pressed link can become (Avery: "If you long click
 * any item that's a hyperlink in Neo, it should give you the option to open it
 * in a new Neo Tab").
 *
 * A Neo tab holds an in-app ROUTE, so only two kinds of link can open in one:
 *  - app:  a page of this app (relative "/app/tasks/12", or the absolute form
 *          on this same origin, which is how links in messages arrive).
 *  - file: a same-origin /api/ file (an attachment, a signed export). It opens
 *          in the /view route, which frames it.
 * Anything else is external: another site cannot live inside a Neo tab (most
 * refuse to be framed), so it gets "Open in browser" instead.
 *
 * "This app" is not only the current origin (Avery: "the vault
 * link is trying to open in a side panel remote browser ... it should just
 * open in Neo"). An instance that moved host keeps answering its old
 * (legacy) hostnames, and links an agent wrote before or after the move can
 * name either. `origin` may therefore be a LIST of this instance's own
 * origins: the first is the one the page is on (relative hrefs resolve
 * against it), the rest are the public base URL and legacy hosts the server
 * reports on /api/me (lib/ownOrigins.ts). None of them is ever hardcoded.
 *
 * Pure (origins and base are arguments) so it is unit-testable.
 */
export type LinkTarget =
  | { kind: 'app'; path: string; href: string }
  | { kind: 'file'; path: string; href: string }
  | { kind: 'external'; href: string }

/** The route that frames a same-origin file inside a tab. */
export const VIEW_ROUTE = '/view'

export function classifyHref(
  rawHref: string | null | undefined,
  origins: string | readonly string[],
  base: string,
): LinkTarget | null {
  const own = typeof origins === 'string' ? [origins] : origins
  const origin = own[0] || ''
  const raw = (rawHref || '').trim()
  if (!raw || raw.startsWith('#')) return null
  let u: URL
  try {
    u = new URL(raw, origin + '/')
  } catch {
    return null
  }
  // mailto:, tel:, javascript:, blob:, data: — never a tab, never a menu.
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return null
  if (!own.includes(u.origin)) return { kind: 'external', href: u.href }

  const b = base.replace(/\/$/, '') // "/app" (or "" when served at the root)
  const p = u.pathname
  if (p.startsWith('/api/')) {
    const src = p + u.search
    return { kind: 'file', path: `${VIEW_ROUTE}?src=${encodeURIComponent(src)}`, href: u.href }
  }
  if (b === '' || p === b || p.startsWith(b + '/')) {
    const inner = (b ? p.slice(b.length) : p) || '/'
    return { kind: 'app', path: inner + u.search + u.hash, href: u.href }
  }
  // Same origin, but outside the app (the marketing site, /static/...).
  return { kind: 'external', href: u.href }
}

/** The /view route only ever frames this origin's own /api/ files. Anything
 *  else (another host, javascript:, a protocol-relative "//evil") is refused,
 *  so the route can't be turned into a framing proxy. */
export function safeViewSrc(src: string | null | undefined): string | null {
  const s = (src || '').trim()
  if (!s.startsWith('/api/') || s.startsWith('//')) return null
  if (/[\u0000-\u001f\\]/.test(s)) return null
  return s
}
