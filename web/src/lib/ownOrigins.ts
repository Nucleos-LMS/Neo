/**
 * This instance's OWN origins: the one this page is on, plus the public base
 * URL and any legacy hosts the server reports on /api/me (`org.public_base_url`,
 * `org.legacy_hosts`). A message link to any of them is a link to THIS app, so
 * it navigates in-app instead of opening the remote browser pane (which is not
 * signed in to Neo) or a separate browser.
 *
 * Nothing here names a hostname: the product is multi-tenant, so the list is
 * whatever the org configured (neo/core/public_urls.py). Fail safe: before
 * /api/me answers, or when nothing is configured, it is the current origin
 * only, which is exactly the old behaviour.
 */
let configured: string[] = []
let publicBase: string | null = null
let legacy: string[] = []

function originOf(raw: string): string | null {
  const s = (raw || '').trim()
  if (!s) return null
  try {
    // A bare legacy hostname ("old.example.org") is served over https.
    const u = new URL(s.includes('://') ? s : `https://${s}`)
    if (u.protocol !== 'https:' && u.protocol !== 'http:') return null
    return u.origin
  } catch {
    return null
  }
}

/** Record what /api/me said (called by getMe). Bad entries are dropped. */
export function setOwnHosts(publicBaseUrl?: string | null, legacyHosts?: readonly string[] | null): void {
  const out: string[] = []
  const base = originOf(publicBaseUrl || '')
  const old: string[] = []
  for (const raw of [publicBaseUrl || '', ...(Array.isArray(legacyHosts) ? legacyHosts : [])]) {
    const o = typeof raw === 'string' ? originOf(raw) : null
    if (o && !out.includes(o)) out.push(o)
    if (o && raw !== publicBaseUrl && o !== base && !old.includes(o)) old.push(o)
  }
  configured = out
  publicBase = base
  legacy = old
}

/**
 * A message link to a LEGACY host of this instance, rewritten to the host the
 * user is on now (or the public base URL when the page itself is on a legacy
 * host or not on http(s), e.g. the native shell). Path, query and fragment are
 * kept. Anything else (relative, other hosts, subdomains of the legacy host,
 * which are separate app services) comes back untouched. Agents copy old-host
 * URLs out of saved text long after a host move.
 */
export function canonicalOwnHref(href: string | undefined, current: string = window.location.origin): string | undefined {
  if (!href || !legacy.length) return href
  let u: URL
  try {
    if (!/^https?:\/\//i.test(href)) return href
    u = new URL(href)
  } catch {
    return href
  }
  if (!legacy.includes(u.origin)) return href
  const target = /^https?:\/\//i.test(current) && !legacy.includes(current) ? current : publicBase
  if (!target) return href
  return target + u.pathname + u.search + u.hash
}

/** [current origin, ...configured own origins], current first. */
export function ownOrigins(current: string = window.location.origin): string[] {
  return [current, ...configured.filter(o => o !== current)]
}
