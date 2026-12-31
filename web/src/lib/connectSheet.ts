import type { ConnectDescribe, ConnectTile, ProviderSummary } from './api'

/**
 * The connect sheet's decisions, as pure functions.
 *
 * One sheet for every service: Pick -> sign in -> plain-language access ->
 * done. The screens live in ConnectSheet / ConnectWizard; WHAT they show is
 * decided here so it can be tested without a browser.
 */

export type AccessItem = { text: string; kind: 'read' | 'write' | 'other' | 'limit' }

/** What the "Neo will be able to" list shows.
 *
 *  A provider-owned app (Microsoft 365, Google, Slack) carries `access`: one
 *  sentence per permission THIS connect asks for. Those win, because they are
 *  the truth about the sign-in. Anything else keeps the category copy in
 *  `capabilities`, whose last line is the limit ("Neo never ..."). */
export function accessView(desc: Pick<ConnectDescribe, 'access' | 'capabilities'>): {
  mode: 'access' | 'capabilities'
  items: AccessItem[]
} {
  const access = (desc.access || []).filter(a => a && a.sentence)
  if (access.length) {
    return {
      mode: 'access',
      items: access.map(a => ({
        text: a.sentence,
        kind: a.group === 'other' ? 'other' : a.writes ? 'write' : 'read',
      })),
    }
  }
  const caps = (desc.capabilities || []).filter(Boolean)
  return {
    mode: 'capabilities',
    items: caps.map((c, i) => ({ text: c, kind: i === caps.length - 1 && caps.length > 1 ? 'limit' : 'read' })),
  }
}

export type Gate = 'connect' | 'ask_admin' | 'blocked' | 'add_back' | 'set_up'

/** Which first screen the sheet opens on.
 *
 *  `ask_admin` is checked BEFORE the method ladder: when the org has not set
 *  the provider's sign-in up, a "Connect" button would only bounce the member
 *  to an error page at the provider. They get one honest sentence and one
 *  button that asks the admin instead. Someone who can do that admin's part
 *  gets the part itself: `add_back` or `set_up`. */
export function sheetGate(desc: Pick<ConnectDescribe, 'provider' | 'provider_ready' | 'chosen' | 'org_setup'>): Gate {
  const org = desc.org_setup
  if (org?.state === 'removed') return org.can_manage ? 'add_back' : 'ask_admin'
  const open = !!desc.chosen && !(desc.provider && desc.provider_ready === false)
  if (org?.state === 'needs_setup' && !open) return org.can_manage ? 'set_up' : 'ask_admin'
  if (desc.provider && desc.provider_ready === false) return 'ask_admin'
  if (!desc.chosen) return 'blocked'
  return 'connect'
}

/** Client-side filter for the Pick screen (the server filters too; this keeps
 *  typing instant). Matches every word, in any order, on name, description
 *  and id. Connected apps stay first. */
export function filterTiles(tiles: ConnectTile[], q: string): ConnectTile[] {
  const words = q.toLowerCase().split(/\s+/).filter(Boolean)
  const hit = (t: ConnectTile) => {
    const hay = `${t.name} ${t.description} ${t.id}`.toLowerCase()
    return words.every(w => hay.includes(w))
  }
  const out = words.length ? tiles.filter(hit) : tiles.slice()
  // Stable sort: connected first, the server's order otherwise.
  return out
    .map((t, i) => [t, i] as const)
    .sort((a, b) => Number(b[0].connected) - Number(a[0].connected) || a[1] - b[1])
    .map(([t]) => t)
}

/** The green chip on a connected tile: name the account, never a bare
 *  "Connected" when the server told us which one (a Google sign-in
 *  read as "Connected" while no Google account was connected at all). */
export function connectedLabel(t: Pick<ConnectTile, 'accounts' | 'account_labels'>): string {
  const labels = (t.account_labels || []).filter(Boolean)
  if (labels.length === 1) return `Connected as ${labels[0]}`
  if (labels.length > 1) return `${labels[0]} +${labels.length - 1}`
  return t.accounts > 1 ? `${t.accounts} accounts` : 'Connected'
}

/** The admin screen's status chip for one provider, in plain words. */
export function providerStatus(p: Pick<ProviderSummary, 'ready' | 'configured' | 'source'>): {
  label: string
  tone: 'green' | 'blue' | 'orange'
} {
  if (!p.ready) return { label: 'Not set up', tone: 'orange' }
  if (p.source === 'settings') return { label: 'Ready', tone: 'green' }
  // Ready, but from the server's own config rather than these settings.
  return { label: 'Ready (server config)', tone: 'blue' }
}

/** Only the fields the admin actually changed go in the PUT, and the secret
 *  only when typed: an untouched form must never blank a stored value. */
export function setupPayload(
  fields: { key: string; secret: boolean; value: string }[],
  edits: Record<string, string>,
  secret: string,
): { values: Record<string, string>; secret?: string } {
  const values: Record<string, string> = {}
  for (const f of fields) {
    if (f.secret) continue
    if (!(f.key in edits)) continue
    const v = edits[f.key].trim()
    if (v !== (f.value || '').trim()) values[f.key] = v
  }
  const s = secret.trim()
  return s ? { values, secret: s } : { values }
}

/** The per-user Google connect a Gmail / Google card should open. A
 *  card named by product ("gmail",
 *  "Google Calendar") rather than by registry slug used to fall back to
 *  /app/integrations -- the "add a new app" screen -- instead of Google's
 *  account picker. Returns null for anything that is not Google, and for the
 *  org Google slots, which are real slugs with their own routes. */
const GOOGLE_CARD_ALIASES = new Set([
  'google', 'gmail', 'googlemail', 'google_mail', 'google_gmail',
  'gmail_personal', 'google_calendar', 'gcal', 'google_drive',
  'google_contacts', 'personal_google', 'google_account', 'google_personal',
])

export function googleConnectRoute(slug: string, provider = ''): string | null {
  const norm = (v: string) => v.trim().toLowerCase().replace(/[\s-]+/g, '_')
  const s = norm(slug)
  if (s) return GOOGLE_CARD_ALIASES.has(s) ? '/auth/google/connect/google_personal' : null
  const p = norm(provider)
  return p && (p.includes('gmail') || p.startsWith('google')) ? '/auth/google/connect/google_personal' : null
}

/** Append the card's named address as Google's login_hint. */
export function withLoginHint(route: string, account: string): string {
  if (!account || !account.includes('@') || !route.startsWith('/auth/google/connect/')) return route
  return `${route}${route.includes('?') ? '&' : '?'}login_hint=${encodeURIComponent(account)}`
}
