import { useEffect, useMemo, useState } from 'react'
import { Key, X } from '@phosphor-icons/react'
import { listVault, type VaultEntry } from '../../lib/api'

/**
 * The vault for the right-pane browser: pick an entry and the username,
 * password and authenticator code are all filled for you.
 *
 * One tap runs the WHOLE sign-in server-side (neo/web/vault_signin.py):
 * username → Next → password → Sign in → (method chooser) → code. Same trust
 * path as before: the plaintext comes from the requester's OWN
 * /api/vault/{id}/reveal over their session and rides the pane's socket; the
 * authenticator code is the ephemeral /otp readout for the SAME entry, fetched
 * only when the page actually asks for one. A model never sees either.
 *
 * Everything below the component is pure and unit-tested (PaneVault.test.ts).
 */

/** Registrable domain (last two labels), good enough to rank entries. */
export function siteOf(raw: string): string {
  let h = ''
  try {
    h = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(raw) ? raw : `https://${raw}`).hostname
  } catch {
    return ''
  }
  const parts = h.toLowerCase().split('.').filter(Boolean)
  return parts.slice(-2).join('.')
}

/** Sites that share ONE login. A Microsoft sign-in bounces between all of
 *  these, so an entry saved for admin.microsoft.com must match
 *  login.microsoftonline.com. */
const FAMILIES: Record<string, string[]> = {
  microsoft: [
    'microsoftonline.com', 'microsoft.com', 'cloud.microsoft', 'office.com',
    'office365.com', 'microsoft365.com', 'live.com', 'azure.com', 'windowsazure.com',
  ],
}
const FAMILY_OF: Record<string, string> = Object.fromEntries(
  Object.entries(FAMILIES).flatMap(([fam, sites]) => sites.map(s => [s, fam])),
)

/** The site family a URL belongs to: a named family, else its own site. */
export function siteFamily(raw: string): string {
  const s = siteOf(raw)
  return s ? FAMILY_OF[s] || s : ''
}

/** Every site a login is used on: its own url plus any added since. */
export function entrySites(e: VaultEntry): string[] {
  return [e.url || '', ...(e.urls || [])].filter(Boolean)
}

/** Is this entry for the given site family (any of its sites)? */
export function entryInFamily(e: VaultEntry, fam: string): boolean {
  return !!fam && entrySites(e).some(u => siteFamily(u) === fam)
}

/** After picking a login BY HAND on a site it isn't saved for, offer to
 *  remember it there ("Use GitHub on git.acme.com from now on?"). Returns
 *  the host and origin to add, or null when it already matches / no site. */
export function siteToOffer(e: VaultEntry, cur: string): { host: string; origin: string } | null {
  if (e.kind !== 'login') return null
  let u: URL
  try {
    u = new URL(cur)
  } catch {
    return null
  }
  if (u.protocol !== 'https:' && u.protocol !== 'http:') return null
  if (!u.hostname || entryInFamily(e, siteFamily(cur))) return null
  return { host: u.host, origin: u.origin }
}

/** A username a login form would actually accept: no spaces, and an email
 *  or a short id. "Acme demo admin" is a label someone typed into
 *  the username box, not a username. */
export function plausibleUsername(u: string | undefined): boolean {
  const v = (u || '').trim()
  if (!v || /\s/.test(v)) return false
  return v.includes('@') || /^[\w.\-+\\]{1,64}$/.test(v)
}

/** Offered as Code only: an authenticator with no usable username/password. */
export function isTotpOnly(e: VaultEntry): boolean {
  return !!e.has_totp && (e.has_password === false || !plausibleUsername(e.username))
}

/** Can one tap sign in with it? */
export function canSignIn(e: VaultEntry): boolean {
  return e.kind === 'login' && !isTotpOnly(e) && plausibleUsername(e.username)
}

const LAST_KEY = 'neo.pane.vault.last.'

export function lastUsed(family: string): string {
  if (!family) return ''
  try {
    return localStorage.getItem(LAST_KEY + family) || ''
  } catch {
    return ''
  }
}

export function rememberLastUsed(family: string, id: string): void {
  if (!family || !id) return
  try {
    localStorage.setItem(LAST_KEY + family, id)
  } catch {
    /* private mode: ranking just falls back */
  }
}

/** Logins only: last-used first, then the same site family, then by label. */
export function rankEntries(
  entries: VaultEntry[],
  cur: string,
  q: string,
  lastId = '',
): VaultEntry[] {
  const fam = siteFamily(cur)
  const needle = q.trim().toLowerCase()
  const score = (e: VaultEntry) =>
    (lastId && e.id === lastId ? 2 : 0) + (entryInFamily(e, fam) ? 1 : 0)
  return entries
    .filter(e => e.kind === 'login')
    .filter(e =>
      !needle ||
      [e.label, e.username, ...entrySites(e)].some(v => (v || '').toLowerCase().includes(needle)),
    )
    .map(e => ({ e, s: score(e) }))
    .sort((a, b) => b.s - a.s || (a.e.label || '').localeCompare(b.e.label || ''))
    .map(x => x.e)
}

/** The entry the one-tap bar offers: a sign-in-able login for THIS site
 *  family, the last-used one when it still qualifies. Never a guess from
 *  another site. */
export function bestSignIn(entries: VaultEntry[], cur: string, lastId = ''): VaultEntry | null {
  const fam = siteFamily(cur)
  if (!fam) return null
  const same = rankEntries(entries, cur, '', lastId).filter(
    e => canSignIn(e) && entryInFamily(e, fam),
  )
  return same[0] || null
}

export type LoginState = { user: boolean; pass: boolean; otp: boolean; chooser: boolean }

/** Show "Sign in as …" only when the page has a login field, the vault has a
 *  match, and no sign-in is already running. */
export function signInBarVisible(
  login: LoginState | null,
  best: VaultEntry | null,
  busy: boolean,
): boolean {
  return !!login && (login.user || login.pass) && !!best && !busy
}

/** Which entry supplies the code when the page asks for one: the entry the
 *  sign-in used if it has an authenticator; else the ONLY authenticator in
 *  the same family; several → let the human pick; none → no code. */
export function otpSource(
  used: VaultEntry | null,
  entries: VaultEntry[],
  cur: string,
): { entry: VaultEntry } | { choices: VaultEntry[] } | null {
  if (used?.has_totp) return { entry: used }
  const fam = siteFamily(cur) || siteFamily(used ? entrySites(used)[0] || '' : '')
  const pool = entries.filter(
    e => e.kind === 'login' && e.has_totp && entryInFamily(e, fam),
  )
  if (pool.length === 1) return { entry: pool[0] }
  if (pool.length > 1) return { choices: pool }
  return null
}

/** The requester's own vault entries, loaded once per pane. */
export function useVaultEntries(enabled: boolean) {
  const [entries, setEntries] = useState<VaultEntry[] | null>(null)
  const [err, setErr] = useState('')
  useEffect(() => {
    if (!enabled || entries !== null) return
    const ac = new AbortController()
    listVault(ac.signal)
      .then(r => {
        if (!r.provisioned) setErr('The vault is not set up yet.')
        setEntries(r.entries || [])
      })
      .catch(e => {
        if (!ac.signal.aborted) setErr(String((e as Error)?.message || 'Could not load the vault.'))
      })
    return () => ac.abort()
  }, [enabled, entries])
  // Swap in a server-updated row (e.g. after Add site) without a reload.
  const update = (row: VaultEntry) =>
    setEntries(list => (list ? list.map(e => (e.id === row.id ? row : e)) : list))
  // Re-read the list (e.g. after a save-to-vault prompt wrote a new login).
  const reload = () => setEntries(null)
  return { entries, err, update, reload }
}

const rowBtn = 'shrink-0 rounded-pill border border-line px-2 py-0.5 hover:bg-bubble'
const primaryBtn = 'shrink-0 rounded-pill bg-blue px-2 py-0.5 font-medium text-on-blue hover:opacity-90'

export function PaneVault({
  cur,
  entries,
  err,
  lastId,
  note,
  onSignIn,
  onFill,
  onCode,
  onClose,
  codeChoices,
}: {
  cur: string
  entries: VaultEntry[] | null
  err: string
  lastId: string
  note: string
  onSignIn: (e: VaultEntry) => void
  onFill: (e: VaultEntry) => void
  onCode: (e: VaultEntry) => void
  onClose: () => void
  /** The page wants a code and several authenticators could supply it. */
  codeChoices?: VaultEntry[] | null
}) {
  const [q, setQ] = useState('')
  const rows = useMemo(
    () => (codeChoices?.length ? codeChoices : rankEntries(entries || [], cur, q, lastId)),
    [entries, cur, q, lastId, codeChoices],
  )
  // The status line ("Filled. Press Sign in on the page.") is about the
  // search it was produced under. Typing a new search, or a search that
  // matches nothing, makes it stale: hide it.
  const [noteQ, setNoteQ] = useState(q)
  useEffect(() => {
    setNoteQ(q)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [note])
  const showNote = !!note && q === noteQ && rows.length > 0

  return (
    <div
      role="dialog"
      aria-label="Sign in from vault"
      className="mb-1.5 rounded-card border border-line bg-paper p-2 text-2xs text-ink shadow-sm"
    >
      <div className="mb-1.5 flex items-center gap-1.5">
        <Key size={13} className="text-ink-soft" />
        <span className="font-medium">{codeChoices?.length ? 'Which authenticator?' : 'Sign in from vault'}</span>
        {!codeChoices?.length && (
          <input
            aria-label="Search the vault"
            value={q}
            onChange={e => setQ(e.target.value)}
            placeholder="Search"
            className="ml-auto w-32 rounded-pill border border-line bg-paper px-2 py-0.5 text-2xs focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
          />
        )}
        <button type="button" aria-label="Close vault" onClick={onClose} className="ml-auto rounded-pill p-1 hover:bg-bubble">
          <X size={12} />
        </button>
      </div>
      {showNote && <p className="mb-1.5 text-ink-soft" data-testid="vault-note">{note}</p>}
      {err ? (
        <p className="text-ink-soft">{err}</p>
      ) : entries === null ? (
        <p className="text-ink-soft">Loading…</p>
      ) : rows.length === 0 ? (
        <p className="text-ink-soft">No saved logins match.</p>
      ) : (
        <ul className="max-h-56 overflow-auto">
          {rows.map(e => {
            const totpOnly = isTotpOnly(e)
            const signIn = !codeChoices?.length && canSignIn(e)
            return (
              <li key={e.id} className="flex items-center gap-1.5 border-t border-line py-1 first:border-t-0">
                <div className="min-w-0 flex-1">
                  <div className="truncate">{e.label || e.url || 'Untitled'}</div>
                  <div className="truncate text-ink-muted">
                    {totpOnly ? 'Authenticator code' : e.username || ''}
                  </div>
                </div>
                {signIn && (
                  <>
                    <button type="button" onClick={() => onFill(e)} title="Only fill the fields" className="shrink-0 px-1 text-ink-muted underline-offset-2 hover:underline">
                      Fill
                    </button>
                    <button type="button" onClick={() => onSignIn(e)} className={primaryBtn}>
                      Sign in
                    </button>
                  </>
                )}
                {e.has_totp && (
                  <button
                    type="button"
                    onClick={() => onCode(e)}
                    title="Type the current authenticator code into the page"
                    className={signIn ? rowBtn : primaryBtn}
                  >
                    Code
                  </button>
                )}
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}
