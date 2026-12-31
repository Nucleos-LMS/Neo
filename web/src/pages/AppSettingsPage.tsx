/**
 * /apps/:slug/settings — everything about an app that is not the app itself.
 *
 * "There should also be an app settings page as part of
 * the echo app system" and "on the apps page I need an easy way to copy a
 * link to share them". Before this, an app's controls lived in a fold-out
 * under its row on Skills & Apps (AppOwnership) and nowhere else; the Home
 * card's mode was only settable through the API.
 *
 * One page, four sections, all backed by endpoints that already existed:
 *   Link        — the shareable Neo link (resolves per viewer; never the
 *                 per-person token URL).
 *   Access      — owners, visibility, named shares, rename, archive, delete
 *                 (the same AppOwnership panel, so one implementation).
 *   Home card   — dashboard.mode / subtitle / card page (dashboard.path).
 *   Permissions — the entitlements the record declares and who granted them.
 * Read-only facts (kind, identity, egress domains) at the bottom.
 */
import { useCallback, useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { backLinkClick } from '../lib/goBack'
import {
  CaretLeft, Check, Copy, GearSix, ArrowSquareOut,
} from '@phosphor-icons/react'
import clsx from 'clsx'
import { AppOwnership } from '../components/AppOwnership'
import { AccentButton } from '../components/ui'
import { useRefreshHandler } from '../lib/refresh'
import {
  listOrgApps, getMe, isAdminRole, updateOrgApp, appShareLink,
  getOrgAppPermissions, setOrgAppPermission,
  type OrgApp, type OrgAppPermission,
} from '../lib/api'

import { assistantName } from '../lib/brand'
import { TopBar, TOP_BAR_LEAD_LINK } from '../components/TopBar'
type CardMode = 'auto' | 'widget' | 'launcher' | 'stat'
const CARD_MODES: { id: CardMode; label: string; blurb: string }[] = [
  { id: 'auto', label: 'Auto', blurb: 'A live view if the app ships a page, otherwise a shortcut' },
  { id: 'widget', label: 'Live view', blurb: 'Frames the app (or its card page) on Home' },
  { id: 'launcher', label: 'Shortcut', blurb: 'An icon that opens the app' },
  { id: 'stat', label: 'Number', blurb: 'A figure Neo renders from the app’s data store' },
]

/** One-tap copy with a short confirmation; shared by the page and the list. */
export function CopyLinkButton({ slug, compact }: { slug: string; compact?: boolean }) {
  const [done, setDone] = useState(false)
  const copy = async () => {
    const link = appShareLink(slug)
    try {
      await navigator.clipboard.writeText(link)
    } catch {
      // Clipboard denied (old WebView, no permission): fall back to a prompt
      // the person can copy out of by hand.
      window.prompt('Copy this link', link)
    }
    setDone(true)
    window.setTimeout(() => setDone(false), 1600)
  }
  return (
    <button
      type="button"
      onClick={copy}
      aria-label="Copy link to this app"
      title="Copy link"
      className={clsx(
        'flex shrink-0 items-center gap-1 rounded-xl text-[13px] font-medium text-ink-soft hover:bg-bubble',
        compact ? 'grid size-8 place-items-center' : 'border border-line px-2.5 py-1',
      )}
    >
      {done ? <Check size={14} weight="bold" className="text-ok" /> : <Copy size={14} />}
      {!compact && (done ? 'Copied' : 'Copy link')}
    </button>
  )
}

export function AppSettingsPage() {
  const navigate = useNavigate()
  const { slug = '' } = useParams()
  const [app, setApp] = useState<OrgApp | null | undefined>(undefined)
  const [me, setMe] = useState<{ email: string; role: string } | null>(null)
  const [perms, setPerms] = useState<{ permissions: OrgAppPermission[]; vocabulary: Record<string, string> } | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const [apps, who] = await Promise.all([listOrgApps(signal), getMe(signal)])
      const found = apps.find(a => a.slug === slug) ?? null
      setApp(found)
      setMe({ email: who.email, role: who.role ?? 'member' })
      if (found) {
        setPerms(await getOrgAppPermissions(slug, signal).catch(() => null))
      }
      setErr(null)
    } catch (e) {
      if (signal?.aborted) return
      setErr(e instanceof Error ? e.message : 'Could not load this app')
    }
  }, [slug])
  useEffect(() => {
    const ac = new AbortController()
    void load(ac.signal)
    return () => ac.abort()
  }, [load])
  useRefreshHandler(() => load())

  const name = app?.display_name || slug
  useEffect(() => {
    document.title = `${name} settings · ${assistantName()}`
  }, [name])

  const manages = !!app && !!me && (
    app._owner === me.email
    || (app._owners ?? []).includes(me.email)
    || me.role === 'super_admin' || me.role === 'owner'
  )

  return (
    <main className="flex min-h-app flex-col bg-canvas text-ink">
      <TopBar
        title={
          <>
            {name} <span className="font-normal text-ink-muted">settings</span>
          </>
        }
        lead={
          <>
            <Link
              to={app?._has_ui ? `/apps/${encodeURIComponent(slug)}` : '/apps'}
              onClick={backLinkClick(navigate)}
              className={TOP_BAR_LEAD_LINK}
              aria-label={app?._has_ui ? `Back to ${name}` : 'Back to Apps'}
            >
              <CaretLeft size={17} />
            </Link>
            <span className="hidden size-8 shrink-0 place-items-center rounded-xl bg-bubble text-ink-soft sm:grid">
              <GearSix size={17} weight="duotone" />
            </span>
          </>
        }
        actions={
          app?._has_ui && (
            <Link
              to={`/apps/${encodeURIComponent(slug)}`}
              className={TOP_BAR_LEAD_LINK}
              aria-label={`Open ${name}`}
              title="Open the app"
            >
              <ArrowSquareOut size={16} />
            </Link>
          )
        }
      />

      <div className="mx-auto flex w-full max-w-[64rem] flex-col gap-4 px-4 py-5 sm:px-6">
        {err && <p className="text-[13px] text-danger">{err}</p>}
        {app === null && (
          <p className="text-[13px] text-ink-muted">
            No app called <code>{slug}</code> is visible to you. It may have been unshared, or it may not exist.
          </p>
        )}
        {app && me && (
          <>
            <section className="rounded-card border border-line bg-paper p-5">
              <h3 className="text-[15px] font-medium text-ink">Link</h3>
              <p className="mt-1 text-[13px] text-ink-muted">
                Share this link; whoever opens it sees the app as themselves, if it is shared with them.
              </p>
              <div className="mt-3 flex flex-wrap items-center gap-2">
                <code className="min-w-0 flex-1 truncate rounded-lg border border-line bg-canvas px-3 py-2 text-[13px] text-ink">
                  {appShareLink(slug)}
                </code>
                <CopyLinkButton slug={slug} />
              </div>
            </section>

            <section className="rounded-card border border-line bg-paper p-5">
              <h3 className="text-[15px] font-medium text-ink">Access</h3>
              <p className="mt-1 text-[13px] text-ink-muted">
                Who owns it, who can see it, and its name.
              </p>
              <div className="mt-3">
                <AppOwnership app={app} me={me.email} role={me.role} onChanged={() => void load()} />
              </div>
            </section>

            <HomeCardSection app={app} manages={manages} onChanged={() => void load()} />

            <section className="rounded-card border border-line bg-paper p-5">
              <h3 className="text-[15px] font-medium text-ink">Permissions</h3>
              <p className="mt-1 text-[13px] text-ink-muted">
                Entitlements this app declares. A declaration needs a grant before the app can use it.
              </p>
              {perms && perms.permissions.length === 0 && (
                <p className="mt-3 text-2xs text-ink-muted">This app declares no permissions.</p>
              )}
              {perms && perms.permissions.length > 0 && (
                <div className="mt-3 divide-y divide-line">
                  {perms.permissions.map(p => (
                    <PermissionRow
                      key={p.permission}
                      slug={slug}
                      row={p}
                      text={p.description || perms.vocabulary[p.permission]}
                      canGrant={isAdminRole(me.role) || manages}
                      onChanged={() => void load()}
                    />
                  ))}
                </div>
              )}
            </section>

            <section className="rounded-card border border-line bg-paper p-5">
              <h3 className="text-[15px] font-medium text-ink">About</h3>
              <dl className="mt-3 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 text-[13px]">
                <dt className="text-ink-muted">Kind</dt><dd className="text-ink">{app.kind}</dd>
                <dt className="text-ink-muted">Identity</dt><dd className="text-ink">{app.identity_mode}</dd>
                {app.category && (<><dt className="text-ink-muted">Category</dt><dd className="text-ink">{app.category}</dd></>)}
                {app.note && (<><dt className="text-ink-muted">Note</dt><dd className="text-ink">{app.note}</dd></>)}
                {Array.isArray((app as { egress_domains?: string[] }).egress_domains) && (
                  <>
                    <dt className="text-ink-muted">Reaches</dt>
                    <dd className="text-ink">{((app as { egress_domains?: string[] }).egress_domains ?? []).join(', ') || 'nothing'}</dd>
                  </>
                )}
              </dl>
            </section>
          </>
        )}
      </div>
    </main>
  )
}

function HomeCardSection({ app, manages, onChanged }: {
  app: OrgApp; manages: boolean; onChanged: () => void
}) {
  const dash = app.dashboard ?? {}
  const [mode, setMode] = useState<CardMode>((dash.mode as CardMode) || 'auto')
  const [subtitle, setSubtitle] = useState(dash.subtitle ?? '')
  const [path, setPath] = useState(dash.path ?? '')
  const [saving, setSaving] = useState(false)
  const [note, setNote] = useState<string | null>(null)
  useEffect(() => {
    setMode((app.dashboard?.mode as CardMode) || 'auto')
    setSubtitle(app.dashboard?.subtitle ?? '')
    setPath(app.dashboard?.path ?? '')
  }, [app])

  const dirty = mode !== ((dash.mode as CardMode) || 'auto')
    || subtitle !== (dash.subtitle ?? '') || path !== (dash.path ?? '')

  const save = async () => {
    setSaving(true)
    try {
      const next: Record<string, unknown> = { mode }
      if (subtitle.trim()) next.subtitle = subtitle.trim()
      if (path.trim()) next.path = path.trim()
      if (dash.data_key) next.data_key = dash.data_key
      const r = await updateOrgApp(app.slug, { dashboard: next })
      if (r.error) throw new Error(r.error)
      setNote('Saved.')
      onChanged()
    } catch (e) {
      setNote(e instanceof Error ? e.message : 'Could not save')
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="rounded-card border border-line bg-paper p-5">
      <h3 className="text-[15px] font-medium text-ink">Home card</h3>
      <p className="mt-1 text-[13px] text-ink-muted">
        How this app appears when someone adds it to their Home. A card page is
        a compact view the app ships for the tile, so the whole app isn’t
        squeezed into it.
      </p>
      <div className="mt-3 flex flex-col gap-2">
        {CARD_MODES.map(m => (
          <button
            key={m.id}
            type="button"
            role="radio"
            aria-checked={mode === m.id}
            disabled={!manages || saving}
            onClick={() => setMode(m.id)}
            className={clsx(
              'flex items-center justify-between gap-3 rounded-lg border px-3 py-2 text-left',
              mode === m.id ? 'border-echo/40 bg-echo-soft/30' : 'border-line bg-bubble/40',
              !manages && 'opacity-70',
            )}
          >
            <span className="min-w-0">
              <span className="block text-[14px] font-medium text-ink">{m.label}</span>
              <span className="block text-2xs text-ink-muted">{m.blurb}</span>
            </span>
            {mode === m.id && <Check size={14} weight="bold" className="shrink-0 text-echo" />}
          </button>
        ))}
      </div>
      <label className="mt-3 block text-2xs text-ink-muted">
        Subtitle
        <input
          value={subtitle}
          disabled={!manages || saving}
          maxLength={120}
          onChange={e => setSubtitle(e.target.value)}
          className="mt-1 w-full rounded-lg border border-line bg-canvas px-3 py-2 text-[13px] text-ink"
          placeholder="One line under the card’s name"
        />
      </label>
      {(mode === 'widget' || mode === 'auto') && (
        <label className="mt-3 block text-2xs text-ink-muted">
          Card page (inside the app’s UI, e.g. <code>card.html</code>)
          <input
            value={path}
            disabled={!manages || saving}
            maxLength={120}
            onChange={e => setPath(e.target.value)}
            className="mt-1 w-full rounded-lg border border-line bg-canvas px-3 py-2 font-mono text-[13px] text-ink"
            placeholder="leave empty to frame the whole app"
          />
        </label>
      )}
      <div className="mt-3 flex items-center gap-3">
        {manages ? (
          <AccentButton onClick={save} disabled={!dirty || saving}>
            {saving ? 'Saving…' : 'Save'}
          </AccentButton>
        ) : (
          <span className="text-2xs text-ink-muted">Only an owner can change the card.</span>
        )}
        {note && <span className="text-2xs text-ink-muted">{note}</span>}
      </div>
    </section>
  )
}

export function PermissionRow({ slug, row, text, canGrant, onChanged }: {
  slug: string; row: OrgAppPermission; text?: string; canGrant: boolean; onChanged: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const flip = async () => {
    setBusy(true)
    setError('')
    try {
      await setOrgAppPermission(slug, row.permission, !row.granted, row.seen)
      onChanged()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'That was not saved.')
      onChanged()
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="flex items-start justify-between gap-3 py-2.5">
      <div className="min-w-0">
        <div className="text-[14px] text-ink">{row.permission}</div>
        {text && <div className="text-2xs text-ink-muted">{text}</div>}
        {error && <div role="alert" className="text-2xs text-ink-muted">{error}</div>}
        {row.granted && row.granted_by && (
          <div className="mt-0.5 text-2xs text-ink-muted">Granted by {String(row.granted_by).split('@')[0]}</div>
        )}
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={row.granted}
        disabled={!canGrant || busy}
        onClick={flip}
        className={clsx(
          'shrink-0 rounded-pill border px-2.5 py-1 text-2xs font-medium',
          row.granted ? 'border-echo bg-echo text-on-echo' : 'border-line text-ink-muted',
          (!canGrant || busy) && 'opacity-60',
        )}
      >
        {row.granted ? 'Granted' : 'Not granted'}
      </button>
    </div>
  )
}
