import clsx from 'clsx'
import { DisconnectButton } from './DisconnectButton'
import type { ConnectedAccount, IntegrationRow, RefreshHealth } from '../lib/api'

/**
 * The connection panel on an app's detail page.
 *
 * Answers what a member could not tell before: WHICH Google address is
 * connected, whether it still works (refresh health, not the access token's
 * one-hour expiry), whether Neo can read its mail, and what it was granted
 * against what the app asks for. One row per address, so a second Google
 * account is visible -- and addable -- instead of silently replacing the first.
 */

const HEALTH: Record<RefreshHealth, { label: string; cls: string }> = {
  ok: { label: 'Refresh OK', cls: 'bg-green-soft text-green-deep' },
  failing: { label: 'Refresh failing', cls: 'bg-orange-soft text-orange-deep' },
  no_refresh_token: { label: 'No refresh token', cls: 'bg-orange-soft text-orange-deep' },
}

/** The short scope name a person can read ("gmail.readonly"). */
export function shortScope(scope: string): string {
  const s = scope.replace(/^https:\/\/www\.googleapis\.com\/auth\//, '')
  return s === 'https://mail.google.com/' ? 'mail (full)' : s
}

/** True when the panel has anything beyond what the generic row shows. */
export function hasConnectionPanel(row: IntegrationRow): boolean {
  const c = row.connection
  if (!c) return false
  return c.signed_in_only || c.accounts.length > 0 || c.required_scopes.length > 0
}

function HealthChip({ health }: { health?: RefreshHealth | null }) {
  if (!health) return null
  const h = HEALTH[health]
  return <span className={clsx('rounded-full px-2 py-0.5 text-2xs font-medium', h.cls)}>{h.label}</span>
}

const pill = 'rounded-full px-3 py-1 text-2xs font-medium transition hover:opacity-90 disabled:opacity-50'

export function ConnectionPanel({
  row,
  busy,
  onDisconnect,
}: {
  row: IntegrationRow
  busy?: boolean
  onDisconnect: (account: string | null) => void
}) {
  const c = row.connection
  if (!c) return null
  const acts = c.actions || {}
  const isGoogle = row.slug.startsWith('google')
  const accounts: ConnectedAccount[] = c.accounts.length
    ? c.accounts
    : c.account && !c.signed_in_only
      ? [{
          account: null, address: c.account, is_default: true, scopes: c.granted_scopes,
          can_read_mail: c.can_read_mail, refresh_health: c.refresh_health ?? null,
        }]
      : []
  const hint = (addr?: string | null) =>
    addr && addr.includes('@') && acts.switch_account
      ? `${acts.switch_account}?login_hint=${encodeURIComponent(addr)}`
      : acts.reauthorize
  const required = c.required_scopes.filter(s => !['openid', 'email', 'profile'].includes(s))
  // Same account, the full ask: Google shows only what is new.
  const grantHref = (addr?: string | null) =>
    addr && addr.includes('@') && acts.switch_account ? hint(addr) : acts.grant_more

  return (
    <div className="flex flex-col gap-2 rounded-xl border border-line px-3 py-2.5">
      <p className="text-2xs font-medium uppercase tracking-wide text-ink-muted">Connected accounts</p>
      {c.signed_in_only && (
        <div className="flex flex-wrap items-center gap-2 text-2xs text-ink-soft">
          <span className="rounded-full bg-orange-soft px-2 py-0.5 font-medium text-orange-deep">Signed in only</span>
          <span>{c.account ? `${c.account} signed in to Neo, but` : 'This sign-in'} gave Neo no access to mail.</span>
          {isGoogle && <span className="text-orange-deep">Can read mail: no</span>}
          {(acts.connect_gmail || acts.connect) && (
            <a href={acts.connect_gmail || acts.connect} className={clsx(pill, 'bg-blue-soft text-blue-deep')}>
              Connect Gmail
            </a>
          )}
        </div>
      )}
      {accounts.length === 0 && !c.signed_in_only && (
        <p className="text-2xs text-ink-muted">No account connected.</p>
      )}
      <ul className="flex flex-col gap-2">
        {accounts.map(a => (
          <li key={a.account ?? a.address ?? 'default'} className="flex flex-col gap-1.5 rounded-lg bg-bubble/60 px-2.5 py-2">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-[13px] font-medium text-ink">{a.address || 'Default account'}</span>
              {a.is_default && accounts.length > 1 && (
                <span className="rounded-full bg-bubble px-2 py-0.5 text-2xs text-ink-muted">default</span>
              )}
              <HealthChip health={a.refresh_health} />
              {isGoogle && (
                <span className={clsx('text-2xs', a.can_read_mail ? 'text-green-deep' : 'text-orange-deep')}>
                  Can read mail: {a.can_read_mail ? 'yes' : 'no'}
                </span>
              )}
            </div>
            {a.last_refresh_error && <p className="text-2xs text-orange">{a.last_refresh_error}</p>}
            {required.length > 0 && (
              // Access is PER ADDRESS: each Google account granted its own
              // scopes, so one shared block would show the default account's
              // grants under every row (uiv-4323).
              <div className="flex flex-col gap-1">
                <div className="flex flex-wrap gap-1.5">
                  {required.map(s => {
                    const has = (a.scopes || []).includes(s)
                    return (
                      <span key={s} className={clsx('rounded-full px-2 py-0.5 font-mono text-2xs',
                        has ? 'bg-green-soft text-green-deep' : 'bg-bubble text-ink-muted line-through')}>
                        {shortScope(s)}
                      </span>
                    )
                  })}
                </div>
                {required.some(s => !(a.scopes || []).includes(s)) && grantHref(a.address) && (
                  <a href={grantHref(a.address)} className={clsx(pill, 'self-start bg-blue-soft text-blue-deep')}>
                    Grant more access
                  </a>
                )}
              </div>
            )}
            <div className="flex flex-wrap gap-2">
              {hint(a.address) && (
                <a href={hint(a.address)} className={clsx(pill, 'bg-blue-soft text-blue-deep')}>Reauthorize</a>
              )}
              {row.actions.includes('disconnect') && (
                <DisconnectButton note={row.disconnect_note} busy={busy}
                  onConfirm={() => onDisconnect(a.account ?? null)}
                  className={clsx(pill, 'bg-bubble text-ink-muted hover:text-ink')} />
              )}
            </div>
          </li>
        ))}
      </ul>
      <div className="flex flex-wrap gap-2">
        {acts.switch_account && accounts.length > 0 && (
          <a href={acts.switch_account} className={clsx(pill, 'bg-bubble text-ink-soft')}>Switch account</a>
        )}
        {acts.add_account && isGoogle && (
          <a href={acts.add_account} className={clsx(pill, 'bg-bubble text-ink-soft')}>
            {accounts.length ? 'Add another Google account' : 'Connect a Google account'}
          </a>
        )}
      </div>
    </div>
  )
}
