import { useEffect, useState } from 'react'
import { BUILD_APP_PROMPT } from '../lib/buildApp'
import clsx from 'clsx'
import { AccentButton } from '../components/ui'
import { CaretDown, CaretLeft, Plug, Plus, PushPin, PushPinSlash, Sparkle, Warning } from '@phosphor-icons/react'
import { useAppPins } from '../hooks/useAppPins'
import { pinId } from '../lib/appPins'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { DeviceConnectButton } from '../components/DeviceConnectButton'
import { WorkspaceSetup } from '../components/WorkspaceSetup'
import { AppOwnership } from '../components/AppOwnership'
import { ConnectWizard } from '../components/ConnectWizard'
import { ConnectSheet } from '../components/ConnectSheet'
import { OrgSetupCard } from '../components/OrgSetupCard'
import { NotYetTested } from '../components/NotYetTested'
import { CredentialSharingControl } from '../components/CredentialSharingControl'
import { ConnectionPanel, hasConnectionPanel } from '../components/ConnectionPanel'

// The connection icon (brand logo → bundled svg → monogram) lives in
// components/AppLogo so the Home dashboard cards render the same treatment.
import { AppLogo as ConnectionLogo } from '../components/AppLogo'
import { BorrowApprovals } from '../components/BorrowApprovals'
import { useRefreshHandler } from '../lib/refresh'
import { getMe, listOrgApps, type OrgApp, type SharingPolicy } from '../lib/api'
import { TopBar, TOP_BAR_LEAD_LINK } from '../components/TopBar'
import { DisconnectButton } from '../components/DisconnectButton'
import { getIntegrations,
  refreshIntegration,
  disconnectIntegration,
  rotateApiKey,
  pauseIntegration,
  enableIntegration,
  createTask,
  postMessage,
  type IntegrationsPayload,
  type IntegrationRow,
  type IntegrationStatus,
  type IntegrationActionResult,
  type CatalogApp,
} from '../lib/api'

/**
 * Integrations surface (B3). Consumes /api/integrations — the same
 * `integrations_registry.list_groups` payload the Jinja /integrations
 * dashboard renders: rows grouped by category, each with a connection
 * status, granted scopes, and token expiry — plus Connect / Refresh /
 * Disconnect actions wired to the JSON /api endpoints (scoped to the
 * signed-in user's own connection namespace; Connect navigates to the
 * row's OAuth start_route).
 *
 * Status mapping (internal → user-facing pill):
 *   connected    → green   "Connected"
 *   expired      → amber   "Needs auth"   (the ticket's "needs refresh")
 *   disconnected → muted   "Disconnected"
 */

type StatusMeta = { label: string; bg: string; color: string; dot: string }

const STATUS_META: Record<string, StatusMeta> = {
  connected: {
    label: 'Connected',
    bg: 'bg-green-soft',
    color: 'text-green-deep',
    dot: 'bg-green',
  },
  expired: {
    label: 'Needs auth',
    bg: 'bg-orange-soft',
    color: 'text-orange-deep',
    dot: 'bg-orange',
  },
  disconnected: {
    label: 'Disconnected',
    bg: 'bg-bubble',
    color: 'text-ink-muted',
    dot: 'bg-ink-muted',
  },
}

function statusMeta(status: IntegrationStatus, row?: IntegrationRow): StatusMeta {
  // A Neo sign-in that granted no data is not "Disconnected" -- it is
  // signed in, and one tap from reading mail.
  if (row?.signed_in_only) {
    return { ...STATUS_META.expired, label: row.status_label || 'Signed in only' }
  }
  return STATUS_META[status] ?? STATUS_META.disconnected
}

/**
 * An APP's status is its BEST method's — not one pill per credential row.
 *
 * The fourth state is the one that didn't exist: `needs_setup` says a human
 * who isn't you has to act. Before it, an app nobody had provisioned reported
 * "Disconnected" and rendered a live Connect button that could only 503.
 */
const APP_STATUS_META: Record<string, StatusMeta> = {
  connected: STATUS_META.connected,
  expired: STATUS_META.expired,
  ready: { label: 'Ready to connect', bg: 'bg-blue-soft', color: 'text-blue-deep', dot: 'bg-blue' },
  needs_setup: { label: 'Needs admin', bg: 'bg-orange-soft', color: 'text-orange-deep', dot: 'bg-orange' },
  unavailable: { label: 'Not available', bg: 'bg-bubble', color: 'text-ink-muted', dot: 'bg-ink-muted' },
}

function appStatusMeta(app: Pick<CatalogApp, 'status' | 'status_label' | 'connected'>): StatusMeta {
  const key = app.status ?? (app.connected > 0 ? 'connected' : 'ready')
  const meta = APP_STATUS_META[key] ?? APP_STATUS_META.ready
  return app.status_label ? { ...meta, label: app.status_label } : meta
}

/** Render a token expiry (epoch seconds) as an absolute date, or null. */
function expiryLabel(row: IntegrationRow): string | null {
  if (!row.expires_at) return null
  // Signed in only: no refresh token, no connection -- an access-token
  // date there reads as health it does not have.
  if (row.signed_in_only) return null
  // With a refresh token the ACCESS token's expiry is noise (it lasts an
  // hour and is re-minted on use); the refresh-health chip is the truth.
  // A row read "Connected" and "Expired Dec 19" at once.
  if (row.refresh_health === 'ok' || row.refresh_health === 'failing') return null
  const ms = row.expires_at * 1000
  const past = ms <= Date.now()
  let when: string
  try {
    when = new Date(ms).toLocaleDateString(undefined, {
      month: 'short',
      day: 'numeric',
      year: 'numeric',
    })
  } catch {
    return null
  }
  return past ? `Expired ${when}` : `Expires ${when}`
}

export function IntegrationsPage() {
  // An OAuth start route bounces here with ?setup=<slug> when the org half
  // of that integration is missing, so Connect and Workspace setup read as
  // one flow instead of dumping the reader on an unexplained page.
  const [searchParams] = useSearchParams()
  const [orgSetupOpen, setOrgSetupOpen] = useState(false)
  const setupSlug = searchParams.get('setup')
  // Two modes since Connections folded into Apps:
  //   ?app=<catalog id>  -> that connected app's DETAILS page (accounts,
  //                         scopes, sharing, runtime, reconnect, disconnect)
  //   no param           -> ADD APP: build a Neo app, or connect a service
  //                         (org connections you can use + ones you sign in to)
  const focusApp = searchParams.get('app')
  const [data, setData] = useState<IntegrationsPayload | null>(null)
  // Runtime app records keyed by slug. Built-ins are absent from this
  // map on purpose — they have no owner, so no ownership UI renders.
  const [orgApps, setOrgApps] = useState<Record<string, OrgApp>>({})
  const [appsNonce, setAppsNonce] = useState(0)
  // Needed to tell 'owned by you' from 'shared by someone'.
  const [myEmail, setMyEmail] = useState<string | null>(null)
  const [myRole, setMyRole] = useState<string | null>(null)
  // The person who sets apps up is never told to ask for access.
  const superAdmin = myRole === 'super_admin' || myRole === 'owner'
  const askLabel = superAdmin ? 'Set up' : 'Request access'
  const [error, setError] = useState<string | null>(null)
  const [open, setOpen] = useState<Record<string, boolean>>({})
  const [busy, setBusy] = useState<Record<string, boolean>>({})
  const [flash, setFlash] = useState<Record<string, { level: 'ok' | 'err'; message: string; link?: string | null }>>({})
  // Inline API-key entry: slug whose key form is open + the typed value.
  // window.prompt() is silently suppressed in the native app's WebView (the
  // tap did nothing — no input ever appeared), so the key form
  // must be a real input rendered in the row's expanded panel.
  const [keyFor, setKeyFor] = useState<string | null>(null)
  const [keyValue, setKeyValue] = useState('')
  const [keyAddress, setKeyAddress] = useState('')
  const [keyIsFor, setKeyIsFor] = useState<string | null>(null)

  const [fetching, setFetching] = useState(false)
  // "Pin to Apps" on every connection card: the same
  // conn:<id> pin the Apps tile menu writes, so it lands in Pinned there.
  const appPins = useAppPins()
  function reload(signal?: AbortSignal) {
    setFetching(true)
    return getIntegrations(signal)
      .then(r => {
        setData(r)
        setError(null)
      })
      .catch(e => {
        if (signal?.aborted) return
        setError(e instanceof Error ? e.message : 'Failed to load integrations')
      })
      .finally(() => setFetching(false))
  }

  useEffect(() => {
    const ctrl = new AbortController()
    reload(ctrl.signal)
    return () => ctrl.abort()
  }, [])

  // Runtime app records, fetched separately and merged by slug. A failure here
  // must never blank the connections list — worst case the ownership controls
  // don't render, which is exactly how it behaved before they existed.
  useEffect(() => {
    const ctrl = new AbortController()
    getMe(ctrl.signal)
      .then(m => {
        setMyEmail((m?.email ?? null) as string | null)
        setMyRole((m?.role ?? null) as string | null)
      })
      .catch(() => {})
    listOrgApps(ctrl.signal)
      .then(list => {
        const next: Record<string, OrgApp> = {}
        for (const a of list) next[a.slug] = a
        setOrgApps(next)
      })
      .catch(() => {})
    return () => ctrl.abort()
  }, [appsNonce])

  useRefreshHandler(() => reload())

  /** Run a refresh/disconnect action, surface its result inline, then reload. */
  async function runAction(slug: string, fn: () => Promise<IntegrationActionResult>) {
    setBusy(b => ({ ...b, [slug]: true }))
    setFlash(f => { const n = { ...f }; delete n[slug]; return n })
    try {
      const r = await fn()
      setFlash(f => ({ ...f, [slug]: { level: r.level ?? 'ok', message: r.message || 'Done', link: r.link } }))
      reload()
    } catch (e) {
      setFlash(f => ({ ...f, [slug]: { level: 'err', message: e instanceof Error ? e.message : 'Action failed' } }))
    } finally {
      setBusy(b => ({ ...b, [slug]: false }))
    }
  }

  /** Open the inline key form for a row (expands the panel so it's visible). */
  function openKeyForm(slug: string, address?: string | null, isFor?: string | null) {
    setOpen(o => ({ ...o, [slug]: true }))
    setKeyFor(slug)
    setKeyValue('')
    setKeyAddress(address ?? '')
    // As it was when the form opened: the row behind it reloads.
    setKeyIsFor(isFor ?? null)
  }

  async function submitKey(slug: string) {
    const trimmed = keyValue.trim()
    if (!trimmed || busy[slug]) return
    setBusy(b => ({ ...b, [slug]: true }))
    setFlash(f => { const n = { ...f }; delete n[slug]; return n })
    try {
      const r = await rotateApiKey(slug, trimmed, keyAddress.trim(), keyIsFor)
      setFlash(f => ({ ...f, [slug]: { level: 'ok', message: r.message || 'Key saved' } }))
      setKeyFor(null)
      setKeyValue('')
      reload()
    } catch (e) {
      // Keep the form open with the value so a typo can be fixed in place.
      setFlash(f => ({ ...f, [slug]: { level: 'err', message: e instanceof Error ? e.message : 'Key validation failed' } }))
    } finally {
      setBusy(b => ({ ...b, [slug]: false }))
    }
  }

  const summary = data?.summary

  // "+ Add connection" spins up a fresh Neo thread seeded with the ask, so
  // Neo drives the whole flow conversationally (runtime app record + vault card —
  // card-provisioned creds self-authorize, no terminal step).
  const [adding, setAdding] = useState(false)
  // CONNECT vs MANAGE are two different surfaces. Connect
  // is a linear modal a first-time user gets through; Manage is where the
  // console — accounts, scopes, sharing, runtime, disconnect — lives, AFTER
  // you are connected. They used to be the same expandable row, which put a
  // management console in front of someone trying to sign in.
  const [wizardApp, setWizardApp] = useState<string | null>(null)
  // The one connect sheet: search every app, then the same wizard (lane A).
  const [sheetOpen, setSheetOpen] = useState(false)
  const [manage, setManage] = useState<Record<string, boolean>>({})
  const navigate = useNavigate()
  const [building, setBuilding] = useState(false)
  // "Build a Neo app" — same seeded-thread pattern as Add connection.
  const startBuildApp = async () => {
    if (building) return
    setBuilding(true)
    try {
      const { task_number } = await createTask()
      await postMessage(task_number, BUILD_APP_PROMPT)
      navigate(`/tasks/${task_number}`)
    } catch {
      setBuilding(false)
    }
  }
  const startAddConnection = async (appName?: string) => {
    if (adding) return
    setAdding(true)
    try {
      const { task_number } = await createTask()
      const what = appName
        ? `I want to connect ${appName} to Neo. `
        : 'I want to add a new connection to Neo. Ask me which service. '
      await postMessage(
        task_number,
        what +
          'Ask me what I want you to be able to do with it, then set it up ' +
          'end to end: register it as a runtime app (no code, no deploy), ' +
          'and give me a secure credential card to fill in ' +
          '(never ask for secrets in chat).',
      )
      navigate(`/tasks/${task_number}`)
    } catch {
      setAdding(false)
    }
  }

  // One connection row (face + expandable panel) — shared by the grouped
  // fallback view AND the app-catalog view (accounts inside an app card).
  const renderRow = (row: IntegrationRow) => {
                  const meta = statusMeta(row.status, row)
                  // On an app's own page a shared sign-in starts open: asking to use
                  // it, or answering someone who asked, is what people come for.
                  const isOpen = open[row.slug] ?? (!!focusApp && !!data?.sharing_access?.[row.slug])
                  const expiry = expiryLabel(row)
                  const hasScopes = (row.scopes?.length ?? 0) > 0
                  // App-Store row face: icon · name · one-line subtitle · ONE
                  // primary action. Everything else (status chips, expiry,
                  // notes, secondary actions) lives in the expandable panel.
                  const needsAuth = row.status !== 'connected'
                  // An unconfigured oauth row has no real Connect to offer —
                  // the route behind it 503s into an admin-only setup page.
                  // Surface it as "Needs setup" instead of a Connect button
                  // that dead-ends (seen on an app nobody
                  // had configured yet); row.note explains it and points at whatever
                  // fallback exists.
                  const setupPending = row.kind === 'oauth' && row.oauth_client_configured === false
                  const canConnect = needsAuth && !setupPending && row.actions?.includes('connect') && row.start_route
                  const canAddKey = needsAuth && row.actions?.includes('rotate_key')
                  const subtitle = row.identity || row.note || ''
                  return (
                    <li
                      key={row.slug}
                      className="rounded-2xl border border-line bg-surface px-4 py-3 shadow-soft transition"
                    >
                      {/* Signed-in-only rows carry a wide "Connect Gmail" action;
                          at phone width it squeezed the account address down
                          to "mem…". Below sm the row wraps and the action takes
                          its own full-width line under the address; desktop is
                          unchanged (sm:flex-nowrap, sm:order-none). */}
                      <div className={clsx(
                        'flex items-center gap-3',
                        row.signed_in_only && row.connect_action && 'flex-wrap sm:flex-nowrap',
                      )}>
                        <button
                          type="button"
                          onClick={() => setOpen(o => ({ ...o, [row.slug]: !isOpen }))}
                          className="flex min-w-0 flex-1 items-center gap-3 text-left"
                        >
                          <ConnectionLogo slug={row.slug} name={row.display_name} iconUrl={row.icon_url} />
                          <span className="min-w-0 flex-1">
                            <span className="block truncate text-[15px] font-medium leading-tight text-ink">
                              {row.display_name}
                            </span>
                            <span className="mt-0.5 flex min-w-0 items-center gap-1.5 text-[12px] text-ink-muted">
                              <span className={clsx('size-1.5 shrink-0 rounded-full', meta.dot)} />
                              <span className="truncate">
                                {subtitle || meta.label}
                              </span>
                            </span>
                          </span>
                        </button>
                        {/* GET-style primary action */}
                        {row.signed_in_only && row.connect_action ? (
                          <AccentButton
                            size="md"
                            className="order-last w-full shrink-0 sm:order-none sm:w-auto"
                            href={row.connect_action.href}
                            data-testid="signed-in-only-connect"
                          >
                            {row.connect_action.label}
                          </AccentButton>
                        ) : canConnect && row.kind === 'browser_session' ? (
                          // No-API connectors: connect via on-device capture in
                          // the native app, streamed browser on plain web.
                          <DeviceConnectButton
                            slug={row.slug}
                            startRoute={row.start_route}
                            reconnect={row.status === 'expired'}
                          />
                        ) : canConnect ? (
                          <AccentButton size="md" className="shrink-0" href={row.start_route ?? undefined}>
                            {row.status === 'expired' ? 'Reconnect' : 'Connect'}
                          </AccentButton>
                        ) : canAddKey ? (
                          <AccentButton size="md" className="shrink-0" disabled={busy[row.slug]}
                            onClick={() => openKeyForm(row.slug, row.address, row.key_for)}>
                            {busy[row.slug] ? 'Saving…' : 'Add key'}
                          </AccentButton>
                        ) : setupPending ? (
                          <button
                            type="button"
                            onClick={() => setOpen(o => ({ ...o, [row.slug]: !isOpen }))}
                            className="shrink-0 rounded-pill bg-bubble px-3 py-1.5 text-[12px] font-medium text-ink-muted"
                          >
                            Needs setup
                          </button>
                        ) : (
                          <button
                            type="button"
                            onClick={() => setOpen(o => ({ ...o, [row.slug]: !isOpen }))}
                            className={clsx(
                              'shrink-0 rounded-pill px-3 py-1.5 text-[12px] font-medium transition',
                              row.status === 'connected'
                                ? 'bg-green-soft text-green-deep'
                                : clsx(meta.bg, meta.color),
                            )}
                          >
                            {row.status === 'connected' ? '✓ Connected' : meta.label}
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => setOpen(o => ({ ...o, [row.slug]: !isOpen }))}
                          aria-label={isOpen ? 'Collapse' : 'Expand'}
                          aria-expanded={isOpen}
                          className="shrink-0 p-1 text-ink-muted"
                        >
                          <CaretDown
                            size={14}
                            className={clsx('transition', isOpen && 'rotate-180')}
                          />
                        </button>
                      </div>

                      {isOpen && (
                        <div className="mt-3 flex flex-col gap-3 border-t border-line pt-3">
                          {/* App ownership + who can SEE it. Renders only for runtime app
                              records: a built-in belongs to the deployment, not to a person,
                              so it has no owner and no visibility to show. Deliberately
                              ABOVE the credential-sharing pills — 'who can see the app' and
                              'whose login it uses' are different questions, and conflating
                              them is how an account gets leaked. */}
                          {orgApps[row.slug] && (
                            <AppOwnership
                              app={orgApps[row.slug]}
                              me={myEmail}
                              role={myRole}
                              onChanged={() => { setAppsNonce(n => n + 1); reload() }}
                            />
                          )}
                          {/* WHO CAN USE THIS SIGN-IN (credential sharing). Renamed from a
                              bare "Sharing" and given a "?" explainer: it sat beside the
                              app-visibility control, also called sharing, and the two mean
                              opposite things -- see the app can use it AS THEMSELVES; this
                              lets them act AS YOU. */}
                          <CredentialSharingControl
                            slug={row.slug}
                            label={row.display_name}
                            value={(data?.sharing?.[row.slug] ?? 'approve') as SharingPolicy}
                            access={data?.sharing_access?.[row.slug]}
                            onChanged={next => {
                              if (next) setData(d => d && ({ ...d, sharing: { ...d.sharing, [row.slug]: next } }))
                              void reload()
                            }}
                          />
                          <div className="flex flex-wrap items-center gap-2">
                            <span
                              className={clsx(
                                'inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-2xs font-medium',
                                meta.bg,
                                meta.color,
                              )}
                            >
                              <span className={clsx('size-1.5 rounded-full', meta.dot)} />
                              {meta.label}
                            </span>
                            <span className="rounded-full bg-bubble px-2 py-0.5 text-2xs font-medium text-ink-soft">
                              {row.kind}
                            </span>
                            {expiry && (
                              <span
                                className={clsx(
                                  'text-2xs',
                                  row.status === 'expired' ? 'text-orange' : 'text-ink-muted',
                                )}
                              >
                                {expiry}
                              </span>
                            )}
                            {row.refresh_label && !hasConnectionPanel(row) && (
                              <span className={clsx('text-2xs',
                                row.refresh_health === 'ok' ? 'text-green-deep' : 'text-orange')}>
                                {row.refresh_label}
                              </span>
                            )}
                          </div>
                          {hasConnectionPanel(row) && (
                            <ConnectionPanel
                              row={row}
                              busy={busy[row.slug]}
                              onDisconnect={acct => runAction(row.slug, () => disconnectIntegration(row.slug, acct))}
                            />
                          )}
                          {row.note && (
                            <p className="text-2xs text-ink-muted">{row.note}</p>
                          )}
                          {row.kind === 'api_key' && row.status !== 'connected' && row.key_help && (
                            <p className="rounded-lg bg-blue-soft/40 px-2.5 py-1.5 text-2xs text-ink-soft">
                              {row.key_help}
                              {row.key_url && (
                                <a
                                  href={row.key_url}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  className="ml-1 font-medium text-blue underline"
                                >
                                  Get your key →
                                </a>
                              )}
                            </p>
                          )}
                          {keyFor === row.slug && (
                            <form
                              onSubmit={e => { e.preventDefault(); submitKey(row.slug) }}
                              className="flex flex-col gap-2 rounded-xl border border-line bg-bubble/40 p-3"
                            >
                              {row.needs_address && (
                                <label className="flex flex-col gap-2 text-2xs font-medium text-ink-soft">
                                  Web address of your {row.display_name}
                                  <input
                                    type="url"
                                    autoFocus
                                    autoComplete="off"
                                    autoCapitalize="off"
                                    spellCheck={false}
                                    value={keyAddress}
                                    onChange={e => setKeyAddress(e.target.value)}
                                    placeholder="https://name.example.com"
                                    className="w-full rounded-xl border border-line bg-surface px-3 py-2 text-[13px] font-normal text-ink outline-none focus:border-blue"
                                  />
                                </label>
                              )}
                              <label
                                htmlFor={`api-key-${row.slug}`}
                                className="text-2xs font-medium text-ink-soft"
                              >
                                {row.display_name} API key
                              </label>
                              <input
                                id={`api-key-${row.slug}`}
                                type="password"
                                autoFocus={!row.needs_address}
                                autoComplete="off"
                                autoCapitalize="off"
                                autoCorrect="off"
                                spellCheck={false}
                                value={keyValue}
                                onChange={e => setKeyValue(e.target.value)}
                                placeholder="Paste the API key"
                                className="w-full rounded-xl border border-line bg-surface px-3 py-2 text-[13px] text-ink outline-none focus:border-blue"
                              />
                              <div className="flex items-center gap-2">
                                <AccentButton type="submit" size="md" disabled={busy[row.slug] || !keyValue.trim() || (row.needs_address && !keyAddress.trim())}>
                                  {busy[row.slug] ? 'Validating…' : 'Save key'}
                                </AccentButton>
                                <button
                                  type="button"
                                  onClick={() => { setKeyFor(null); setKeyValue('') }}
                                  className="rounded-full bg-bubble px-3 py-1 text-2xs font-medium text-ink-muted transition hover:text-ink"
                                >
                                  Cancel
                                </button>
                              </div>
                            </form>
                          )}
                          {row.last_refresh_error && (
                            <div className="flex items-start gap-2 rounded-xl bg-orange-soft/40 px-3 py-2 text-2xs text-ink-soft">
                              <Warning
                                size={14}
                                weight="duotone"
                                className="mt-0.5 shrink-0 text-orange"
                              />
                              <span>{row.last_refresh_error}</span>
                            </div>
                          )}
                          {hasScopes && (
                            <div>
                              <p className="mb-1.5 text-2xs font-medium uppercase tracking-wide text-ink-muted">
                                Scopes
                              </p>
                              <div className="flex flex-wrap gap-1.5">
                                {row.scopes.map(scope => (
                                  <span
                                    key={scope}
                                    className="rounded-full bg-bubble px-2 py-0.5 font-mono text-2xs text-ink-soft"
                                  >
                                    {scope}
                                  </span>
                                ))}
                              </div>
                            </div>
                          )}
                      {/* Secondary actions live in the expanded panel — the
                          face keeps its single App-Store-style button. */}
                      {(row.actions?.length ?? 0) > 0 && (
                        <div className="mt-3 flex flex-wrap items-center gap-2">
                          {row.actions.includes('connect') && row.start_route && !setupPending && (
                            <a
                              href={row.start_route}
                              className="rounded-full bg-blue-soft px-3 py-1 text-2xs font-medium text-blue-deep transition hover:opacity-90"
                            >
                              Connect
                            </a>
                          )}
                          {row.actions.includes('refresh') && (
                            <button
                              type="button"
                              disabled={busy[row.slug]}
                              onClick={() => runAction(row.slug, () => refreshIntegration(row.slug))}
                              className="rounded-full bg-bubble px-3 py-1 text-2xs font-medium text-ink-soft transition hover:text-ink disabled:opacity-50"
                            >
                              {busy[row.slug] ? 'Refreshing…' : 'Refresh'}
                            </button>
                          )}
                          {row.token_present && row.actions.includes('disconnect') && (
                            <DisconnectButton
                              note={row.disconnect_note}
                              busy={busy[row.slug]}
                              onConfirm={() => runAction(row.slug, () => disconnectIntegration(row.slug))}
                              className="rounded-full bg-bubble px-3 py-1 text-2xs font-medium text-ink-muted transition hover:text-ink disabled:opacity-50"
                            />
                          )}
                          {row.actions.includes('rotate_key') && (
                            <button
                              type="button"
                              disabled={busy[row.slug]}
                              onClick={() => keyFor === row.slug
                                ? setKeyFor(null)
                                : openKeyForm(row.slug, row.address, row.key_for)}
                              className="rounded-full bg-bubble px-3 py-1 text-2xs font-medium text-ink-soft transition hover:text-ink disabled:opacity-50"
                            >
                              {busy[row.slug]
                                ? 'Saving…'
                                : row.status === 'connected' ? 'Rotate key' : 'Add key'}
                            </button>
                          )}
                          {row.actions.includes('pause') && (
                            <button
                              type="button"
                              disabled={busy[row.slug]}
                              onClick={() => runAction(row.slug, () => pauseIntegration(row.slug))}
                              className="rounded-full bg-bubble px-3 py-1 text-2xs font-medium text-ink-muted transition hover:text-ink disabled:opacity-50"
                            >
                              {busy[row.slug] ? 'Pausing…' : 'Pause'}
                            </button>
                          )}
                          {row.actions.includes('enable') && (
                            <button
                              type="button"
                              disabled={busy[row.slug]}
                              onClick={() => runAction(row.slug, () => enableIntegration(row.slug))}
                              className="rounded-full bg-blue-soft px-3 py-1 text-2xs font-medium text-blue-deep transition hover:opacity-90 disabled:opacity-50"
                            >
                              {busy[row.slug] ? 'Enabling…' : 'Enable'}
                            </button>
                          )}
                          {flash[row.slug] && (
                            <span
                              className={clsx(
                                'text-2xs',
                                flash[row.slug].level === 'err' ? 'text-orange' : 'text-green',
                              )}
                            >
                              {flash[row.slug].message}
                              {flash[row.slug].link && (
                                <>
                                  {' '}
                                  <a href={flash[row.slug].link!} target="_blank" rel="noopener noreferrer" className="underline">
                                    Open the page
                                  </a>
                                </>
                              )}
                            </span>
                          )}
                        </div>
                      )}
                        </div>
                      )}
                    </li>
                  )
  }

  const isConnectedApp = (a: CatalogApp) =>
    a.status === 'connected' || a.status === 'expired' || a.connected > 0
  const focused = focusApp ? data?.catalog?.apps?.find(a => a.id === focusApp) ?? null : null
  const headerTitle = focusApp ? (focused?.name ?? 'Connection') : 'Add app'
  const catalogShown = focusApp
    ? (focused ? [focused] : [])
    // Neo apps (kind app/service) also carry connection rows; they are added
    // from "Build a Neo app", not listed here as something to connect.
    : (data?.catalog?.apps ?? []).filter(a => !isConnectedApp(a)
        && !['app', 'service'].includes(orgApps[a.id]?.kind ?? ''))

  return (
    <main className="min-h-app bg-canvas text-ink">
      {/* Clean glass nav — page-specific elements (count, Add button) live in
          the page hero below, NOT crowded into the top-level nav (they were
          crushing the nav icons on mobile). */}
      <TopBar
        title={headerTitle}
        busy={fetching}
        lead={
          <Link to="/apps" className={TOP_BAR_LEAD_LINK} aria-label="Back to Apps">
            <CaretLeft size={17} />
          </Link>
        }
      />

      {error ? (
        <div className="mx-auto max-w-[64rem] px-4 py-16 text-center sm:px-8">
          <p className="text-[15px] font-medium text-ink">Couldn't load integrations</p>
          <p className="mt-1 text-[13px] text-ink-muted">{error}</p>
        </div>
      ) : !data ? (
        <ul className="mx-auto flex max-w-[64rem] flex-col gap-3 px-4 py-5 sm:px-8" aria-busy="true">
          {Array.from({ length: 5 }).map((_, i) => (
            <li key={i} className="rounded-2xl border border-line bg-surface p-4">
              <div className="flex items-center gap-3">
                <span className="size-8 shrink-0 animate-pulse rounded-xl bg-line" />
                <span className="h-3.5 w-40 animate-pulse rounded-pill bg-line" />
              </div>
            </li>
          ))}
        </ul>
      ) : data.error ? (
        <div className="mx-auto max-w-[64rem] px-4 py-16 text-center sm:px-8">
          <p className="text-[15px] font-medium text-ink">Integrations unavailable</p>
          <p className="mt-1 text-[13px] text-ink-muted">
            Neo couldn't read the connection registry right now.
          </p>
        </div>
      ) : data.groups.length === 0 ? (
        <div className="mx-auto max-w-[64rem] px-4 py-16 text-center sm:px-8">
          <p className="text-[15px] font-medium text-ink">No integrations</p>
          <p className="mt-1 text-[13px] text-ink-muted">
            Connected accounts will appear here once they're set up.
          </p>
        </div>
      ) : (
        <div className="mx-auto flex max-w-[64rem] flex-col gap-7 px-4 py-5 sm:px-8">
          {/* App-Store-style hero: big title + count, with Add as the page's
              one primary action. */}
          <div className="flex items-end justify-between gap-3 px-1">
            <div>
              <h1 className="text-[26px] font-semibold leading-tight text-ink">{headerTitle}</h1>
              <p className="mt-0.5 text-[13px] text-ink-muted tnum">
                {focusApp
                  ? 'Connected app · your account, sharing and access'
                  : summary
                    ? `Build a Neo app, or connect a service · ${summary.connected} connected`
                    : 'Build a Neo app, or connect a service'}
              </p>
            </div>
          </div>
          {!focusApp && (
            <div className="grid gap-3 sm:grid-cols-3">
              <button
                type="button"
                onClick={() => setSheetOpen(true)}
                className="flex items-center gap-3 rounded-2xl border border-line bg-surface p-4 text-left shadow-soft transition hover:border-ink"
              >
                <span className="grid size-11 shrink-0 place-items-center rounded-2xl bg-green-soft text-green-deep">
                  <Plug size={22} weight="duotone" />
                </span>
                <span className="min-w-0">
                  <span className="block text-[15px] font-semibold text-ink">Connect an app</span>
                  <span className="block text-[12px] text-ink-muted">Mail, calendar, chat and more, in one tap.</span>
                </span>
              </button>
              <button
                type="button"
                onClick={() => void startBuildApp()}
                disabled={building}
                className="flex items-center gap-3 rounded-2xl border border-line bg-surface p-4 text-left shadow-soft transition hover:border-ink disabled:opacity-50"
              >
                <span className="grid size-11 shrink-0 place-items-center rounded-2xl bg-purple-soft text-purple-deep">
                  <Sparkle size={22} weight="duotone" />
                </span>
                <span className="min-w-0">
                  <span className="block text-[15px] font-semibold text-ink">Build a Neo app</span>
                  <span className="block text-[12px] text-ink-muted">Describe it and Neo builds it in a task.</span>
                </span>
              </button>
              <button
                type="button"
                onClick={() => void startAddConnection()}
                disabled={adding}
                className="flex items-center gap-3 rounded-2xl border border-line bg-surface p-4 text-left shadow-soft transition hover:border-ink disabled:opacity-50"
              >
                <span className="grid size-11 shrink-0 place-items-center rounded-2xl bg-blue-soft text-blue-deep">
                  <Plus size={22} weight="bold" />
                </span>
                <span className="min-w-0">
                  <span className="block text-[15px] font-semibold text-ink">Connect something else</span>
                  <span className="block text-[12px] text-ink-muted">Any site or API that isn't listed below.</span>
                </span>
              </button>
            </div>
          )}
          {focusApp && !focused && (
            <div className="rounded-2xl border border-line bg-surface p-4 text-[13px] text-ink-muted">
              This connection isn't on your list any more. <Link to="/apps" className="text-blue underline">Back to Apps</Link>
            </div>
          )}
          {focusApp && (
            <OrgSetupCard appId={focusApp} nonce={appsNonce} onOpen={() => setOrgSetupOpen(true)} />
          )}
          {/* ORG-level setup (super-admin): an integration needs its OAuth
              client here before anyone can Connect. Lived only on the legacy
              Jinja page until recently — an unconfigured in-app Connect
              used to eject the user into that other-looking page. */}
          {!focusApp && <WorkspaceSetup focusSlug={setupSlug} />}
          {/* Owner's approvals inbox — self-hides when nothing is pending. */}
          {!focusApp && <BorrowApprovals />}
          {data.catalog?.apps?.length ? (
            <>
              {!focusApp && catalogShown.length > 0 && (
                <h2 className="-mb-4 px-1 text-2xs font-medium uppercase tracking-wide text-ink-muted">
                  Connect an app
                </h2>
              )}
              {/* CATALOG VIEW — one card per APP; accounts are rows inside.
                  Generic description; personal notes stay per-connection. */}
              {catalogShown.map(app => {
                const meta = appStatusMeta(app)
                const live = app.status === 'connected'
                // On a details page the console IS the page: always open.
                const isManaging = !!focusApp || !!manage[app.id]
                return (
                <section
                  key={app.id}
                  className="rounded-2xl border border-line bg-surface p-4 shadow-soft"
                >
                  <div className="flex items-start gap-3">
                    <ConnectionLogo
                      slug={app.icon || app.id}
                      name={app.name}
                      iconUrl={app.connections[0]?.icon_url}
                    />
                    <div className="min-w-0 flex-1">
                      <h2 className="text-[16px] font-semibold leading-tight text-ink">
                        {app.name}
                      </h2>
                      {/* ONE status, in plain language — the outcome of the
                          best available method, not "disconnected · browser_session". */}
                      <span className={clsx(
                        'mt-1 inline-flex items-center gap-1.5 rounded-pill px-2 py-0.5 text-2xs font-medium',
                        meta.bg, meta.color,
                      )}>
                        <i className={clsx('size-1.5 rounded-full', meta.dot)} />
                        {superAdmin && app.status === 'needs_setup' ? 'Not set up' : meta.label}
                      </span>
                      {app.not_yet_tested && <NotYetTested className="ml-2" />}
                      {appPins.pins !== null && (() => {
                        const pid = pinId('conn', app.id)
                        const on = appPins.isPinned(pid)
                        return (
                          <button
                            type="button"
                            onClick={() => appPins.toggle(pid)}
                            aria-pressed={on}
                            title={on ? 'Remove from the top of Apps' : 'Pin to the top of your Apps page'}
                            className="ml-2 inline-flex items-center gap-1 rounded-pill border border-line px-2 py-0.5 text-2xs font-medium text-ink-soft transition hover:bg-bubble hover:text-ink"
                          >
                            {on
                              ? <><PushPinSlash size={11} /> Unpin from Apps</>
                              : <><PushPin size={11} /> Pin to Apps</>}
                          </button>
                        )
                      })()}
                      {app.description && (
                        <p className="mt-1 text-[12px] leading-snug text-ink-muted">
                          {app.description}
                        </p>
                      )}
                    </div>
                    {/* ONE button. Neo picks the method; the user never
                        chooses between "Salesforce" and "Salesforce (browser
                        session)" — that was an engineering decision on a
                        consumer screen. */}
                    {!live && (
                      <button
                        type="button"
                        onClick={() => setWizardApp(app.id)}
                        className={clsx(
                          'shrink-0 rounded-pill px-4 py-1.5 text-[13px] font-semibold transition hover:brightness-110',
                          // Blue = you can go. Outline = all you can do is
                          // ask. Dressing a blocked app in the primary
                          // action is how the dead button read as live.
                          app.status === 'needs_setup' || app.status === 'unavailable'
                            ? 'border border-line text-ink-soft hover:bg-bubble'
                            : 'bg-blue text-on-blue',
                        )}
                      >
                        {app.status === 'expired' ? 'Reconnect'
                          : app.status === 'needs_setup' || app.status === 'unavailable'
                            ? askLabel
                            : 'Connect'}
                      </button>
                    )}
                    {live && app.multi_account && (
                      <button
                        type="button"
                        onClick={() => setWizardApp(app.id)}
                        className="shrink-0 rounded-pill border border-line px-2.5 py-1 text-2xs font-medium text-ink-soft transition hover:bg-bubble hover:text-ink"
                      >
                        + Add account
                      </button>
                    )}
                  </div>
                  {/* The blocked method stays VISIBLE rather than hidden: the
                      user should learn there's a better way in later, without
                      ever being stopped by it now. */}
                  {(app.methods || []).some(m => m.status === 'unavailable') && !live && (
                    <p className="mt-2.5 rounded-xl bg-bubble px-3 py-2 text-[12px] leading-snug text-ink-muted">
                      {(app.methods || []).find(m => m.status === 'unavailable')?.reason}
                      {app.chosen && ` Neo will use ${app.chosen.label} meanwhile.`}
                    </p>
                  )}
                  {/* MANAGE — the console, after you're connected. */}
                  {!focusApp && <button
                    type="button"
                    onClick={() => setManage(m => ({ ...m, [app.id]: !m[app.id] }))}
                    className="mt-3 inline-flex items-center gap-1 text-2xs font-medium text-ink-muted transition hover:text-ink"
                    aria-expanded={isManaging}
                  >
                    <CaretDown
                      size={11}
                      weight="bold"
                      className={clsx('transition-transform', isManaging && 'rotate-180')}
                    />
                    {isManaging ? 'Hide details' : 'Manage'}
                    {/* ACCOUNTS, not rows. An app with two connection rows
                        and nothing connected said "2 accounts" — Salesforce
                        read as if the user already had two. A row is a
                        METHOD until something is signed in on it. */}
                    {app.connected > 1 && ` (${app.connected} accounts)`}
                  </button>}
                  {isManaging && (
                    <ul className="mt-2 flex flex-col gap-2">
                      {app.connections.map(renderRow)}
                    </ul>
                  )}
                </section>
                )
              })}

              {!focusApp && (data.catalog.available?.length ?? 0) > 0 && (
                <section>
                  <h2 className="px-1 text-2xs font-medium uppercase tracking-wide text-ink-muted">
                    More to connect
                  </h2>
                  <ul className="mt-2 flex flex-col gap-2">
                    {data.catalog.available.map(a => (
                      <li
                        key={a.id}
                        className="flex items-center gap-3 rounded-2xl border border-line bg-surface px-4 py-3 shadow-soft"
                      >
                        <ConnectionLogo slug={a.icon || a.id} name={a.name} />
                        <span className="min-w-0 flex-1">
                          <span className="block truncate text-[15px] font-medium text-ink">
                            {a.name}
                          </span>
                          <span className="block truncate text-[12px] text-ink-muted">
                            {a.description}
                          </span>
                        </span>
                        {/* Same honesty rule as the cards above: a blue
                            Connect is a promise that something will happen
                            when you tap it. An app with no startable method
                            gets the outline treatment and says what the tap
                            actually does. */}
                        <button
                          type="button"
                          onClick={() => setWizardApp(a.id)}
                          className={clsx(
                            'shrink-0 rounded-pill px-4 py-1.5 text-[13px] font-semibold transition hover:brightness-110',
                            a.status === 'needs_setup' || a.status === 'unavailable'
                              ? 'border border-line text-ink-soft hover:bg-bubble'
                              : 'bg-blue text-on-blue',
                          )}
                        >
                          {a.status === 'needs_setup' || a.status === 'unavailable'
                            ? askLabel
                            : 'Connect'}
                        </button>
                      </li>
                    ))}
                  </ul>
                </section>
              )}

              {!focusApp && <button
                type="button"
                onClick={() => startAddConnection()}
                disabled={adding}
                className="rounded-2xl border border-dashed border-line px-4 py-4 text-center text-[13px] text-ink-muted transition hover:border-ink hover:text-ink disabled:opacity-50"
              >
                Don't see your app? Create a new connection with Neo →
              </button>}
            </>
          ) : (
            data.groups.map(group => (
              <section key={group.title}>
                <div className="flex items-baseline justify-between px-1">
                  <h2 className="text-2xs font-medium uppercase tracking-wide text-ink-muted">
                    {group.title}
                  </h2>
                  <span className="text-2xs text-ink-muted tnum">
                    {group.connected}/{group.total} connected
                  </span>
                </div>
                <ul className="mt-2 flex flex-col gap-3">
                  {group.rows.map(renderRow)}
                </ul>
              </section>
            ))
          )}
        </div>
      )}
      {sheetOpen && (
        <ConnectSheet
          onClose={() => setSheetOpen(false)}
          onConnected={() => reload()}
        />
      )}
      {orgSetupOpen && focusApp && (
        <ConnectWizard
          appId={focusApp} orgSetup
          onClose={() => setOrgSetupOpen(false)}
          onConnected={() => { setAppsNonce(n => n + 1); reload() }}
        />
      )}
      {wizardApp && (
        <ConnectWizard
          appId={wizardApp}
          onClose={() => setWizardApp(null)}
          onConnected={() => reload()}
        />
      )}
    </main>
  )
}
