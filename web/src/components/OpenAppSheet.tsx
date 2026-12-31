import { useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { ArrowSquareOut, Cloud, Desktop, GearSix, WarningCircle, X } from '@phosphor-icons/react'
import { AppLogo } from './AppLogo'
import type { CatalogApp, IntegrationRow } from '../lib/api'

/**
 * "Where should this open?" — what tapping a connected (external) app does
 * (Avery: "they don't open in new page when clicked and give open
 * options; tunnel, link on device etc").
 *
 *   This device    the site in a new tab/window. Nothing runs on Neo.
 *   On Neo         Neo's streamed browser (the same /browser-session window a
 *                  browser-session sign-in uses, Vault autofill included).
 *   <your device>  that streamed window, backed by the Chrome on your own
 *                  machine over the desktop bridge — for sites that do
 *                  not work from a server. Offline devices stay listed, greyed out.
 *
 * Neo-side options need a browser-session connection; OAuth / API-key apps
 * (Google, ClickUp…) are used through their API, so the sheet says so instead
 * of offering a button that can't work.
 */

export type OpenTarget = { kind: 'device' } | { kind: 'neo' } | { kind: 'runtime'; label: string }

type RuntimeDevice = {
  label: string
  online?: boolean
  bridge_ready?: boolean
  seconds_ago?: number | null
}

const REMEMBER_KEY = (appId: string) => `neo.apps.openTarget.v1.${appId}`

export function rememberedTarget(appId: string): OpenTarget | null {
  try {
    const raw = localStorage.getItem(REMEMBER_KEY(appId))
    const t = raw ? (JSON.parse(raw) as OpenTarget) : null
    return t && (t.kind === 'device' || t.kind === 'neo' || (t.kind === 'runtime' && !!t.label)) ? t : null
  } catch {
    return null
  }
}

export function forgetTarget(appId: string) {
  try { localStorage.removeItem(REMEMBER_KEY(appId)) } catch { /* private mode */ }
}

function remember(appId: string, t: OpenTarget) {
  try { localStorage.setItem(REMEMBER_KEY(appId), JSON.stringify(t)) } catch { /* private mode */ }
}

/** The connection a tap should act on: the first connected row that can be
 *  opened, else any connected row, else the first row. */
export function primaryRow(app: CatalogApp): IntegrationRow | undefined {
  const rows = app.connections ?? []
  const live = rows.filter(r => r.status === 'connected')
  return live.find(r => r.browser_platform) ?? live.find(r => r.open_url) ?? live[0] ?? rows[0]
}

export function openUrlFor(app: CatalogApp): string | null {
  const rows = app.connections ?? []
  const u = primaryRow(app)?.open_url || rows.find(r => r.open_url)?.open_url || null
  return u && /^https:\/\//i.test(u) ? u : null
}

export function platformFor(app: CatalogApp): string | null {
  const rows = app.connections ?? []
  return primaryRow(app)?.browser_platform || rows.find(r => r.browser_platform)?.browser_platform || null
}

/** Run a target. Opens a window synchronously (popup blockers only allow a
 *  window.open inside the tap) and then points it where the server says.
 *  Returns an error line for the sheet, or null when it opened. */
export async function launch(app: CatalogApp, t: OpenTarget): Promise<string | null> {
  if (t.kind === 'device') {
    const url = openUrlFor(app)
    if (!url) return `${app.name} has no web address on record.`
    window.open(url, '_blank', 'noopener,noreferrer')
    return null
  }
  const platform = platformFor(app)
  if (!platform) return `${app.name} is used through its API, so there's no browser to open on Neo.`
  const runtime = t.kind === 'neo' ? 'vps' : t.label
  const w = window.open('about:blank', `neo-open-${platform}`, 'width=600,height=760')
  try {
    const r = await fetch(`/api/browser-connect/${encodeURIComponent(platform)}/open`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ runtime }),
    })
    const d = (await r.json()) as { ok?: boolean; url?: string; error?: string; label?: string }
    if (!d.ok || !d.url) {
      w?.close()
      if (d.error === 'device_offline') return `${d.label || runtime} isn't reachable right now. Open the Neo app on it, or pick another option.`
      return `Couldn't open ${app.name} (${d.error || r.status}).`
    }
    if (w) w.location.href = d.url
    else window.location.href = d.url // popup blocked: plain navigation
    return null
  } catch (e) {
    w?.close()
    return `Couldn't open ${app.name}: ${e instanceof Error ? e.message : 'network error'}.`
  }
}

function ago(s?: number | null) {
  if (s == null) return 'offline'
  if (s < 120) return 'just now'
  if (s < 3600) return `seen ${Math.round(s / 60)} min ago`
  if (s < 86400) return `seen ${Math.round(s / 3600)} h ago`
  return `seen ${Math.round(s / 86400)} d ago`
}

export function OpenAppSheet({
  app, onClose, onDetails,
}: {
  app: CatalogApp
  onClose: () => void
  onDetails: () => void
}) {
  const [devices, setDevices] = useState<RuntimeDevice[] | null>(null)
  const [keep, setKeep] = useState(false)
  const [busy, setBusy] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const panel = useRef<HTMLDivElement>(null)
  const url = openUrlFor(app)
  const platform = platformFor(app)
  const expired = app.status === 'expired' || (app.connections ?? []).every(r => r.status !== 'connected')
  const host = url ? new URL(url).host.replace(/^www\./, '') : null

  useEffect(() => {
    if (!platform) return
    const ctrl = new AbortController()
    fetch('/api/desktop/status', { signal: ctrl.signal })
      .then(r => r.json())
      .then((d: { ok?: boolean; devices?: RuntimeDevice[] }) => setDevices(d?.ok && Array.isArray(d.devices) ? d.devices : []))
      .catch(() => setDevices([]))
    return () => ctrl.abort()
  }, [platform])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    panel.current?.focus()
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  const go = async (t: OpenTarget, key: string) => {
    setErr(null)
    setBusy(key)
    const e = await launch(app, t)
    setBusy(null)
    if (e) return setErr(e)
    if (keep) remember(app.id, t)
    onClose()
  }

  const Row = ({
    k, Icon, title, sub, onClick, disabled,
  }: {
    k: string
    Icon: typeof Cloud
    title: string
    sub: string
    onClick?: () => void
    disabled?: boolean
  }) => (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled || !!busy}
      className={clsx(
        'flex w-full items-center gap-3 rounded-xl px-3 py-2.5 text-left transition',
        disabled ? 'opacity-45' : 'hover:bg-bubble active:bg-bubble',
      )}
    >
      <span className="grid size-9 shrink-0 place-items-center rounded-full bg-bubble text-ink-soft">
        <Icon size={18} weight="duotone" />
      </span>
      <span className="min-w-0 flex-1">
        <span className="block text-[14px] font-medium text-ink">{busy === k ? 'Opening…' : title}</span>
        <span className="block truncate text-2xs text-ink-muted">{sub}</span>
      </span>
    </button>
  )

  return (
    <div className="va-fixed fixed inset-0 z-[90] flex items-end justify-center sm:items-center" role="presentation">
      <button type="button" aria-label="Close" onClick={onClose} className="absolute inset-0 bg-black/40" />
      <div
        ref={panel}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-label={`Open ${app.name}`}
        className="relative w-full max-w-sm rounded-t-3xl border border-line bg-surface p-3 pb-[max(0.75rem,env(safe-area-inset-bottom))] shadow-lift outline-none sm:rounded-3xl"
      >
        <div className="flex items-center gap-3 px-2 pb-2 pt-1">
          <span className="block size-10 [&>span]:!size-10">
            <AppLogo slug={app.icon || app.id} name={app.name} iconUrl={primaryRow(app)?.icon_url} />
          </span>
          <span className="min-w-0 flex-1">
            <span className="block truncate text-[15px] font-semibold text-ink">Open {app.name}</span>
            <span className="block truncate text-2xs text-ink-muted">{host ?? 'Where should this open?'}</span>
          </span>
          <button type="button" onClick={onClose} aria-label="Close" className="grid size-8 place-items-center rounded-full text-ink-muted hover:bg-bubble">
            <X size={16} weight="bold" />
          </button>
        </div>

        {expired && (
          <button
            type="button"
            onClick={onDetails}
            className="mb-1 flex w-full items-center gap-2 rounded-xl bg-orange-soft px-3 py-2 text-left text-[13px] text-orange-deep"
          >
            <WarningCircle size={16} weight="fill" />
            The sign-in expired. Reconnect first.
          </button>
        )}

        <Row
          k="device"
          Icon={ArrowSquareOut}
          title="This device"
          sub={url ? `New tab · ${host}` : 'No web address on record for this app'}
          disabled={!url}
          onClick={() => go({ kind: 'device' }, 'device')}
        />
        <Row
          k="neo"
          Icon={Cloud}
          title="On Neo"
          sub={platform ? "Neo's browser, signed in with your saved session" : 'Used through its API, so there is no browser to open'}
          disabled={!platform}
          onClick={() => go({ kind: 'neo' }, 'neo')}
        />
        {platform && (devices ?? []).map(d => (
          <Row
            key={d.label}
            k={`rt:${d.label}`}
            Icon={Desktop}
            title={`On ${d.label}`}
            sub={d.bridge_ready ? 'Chrome on your machine, through the Neo app' : `Not reachable · ${ago(d.seconds_ago)}`}
            disabled={!d.bridge_ready}
            onClick={() => go({ kind: 'runtime', label: d.label }, `rt:${d.label}`)}
          />
        ))}
        {platform && devices == null && <p className="px-3 py-1 text-2xs text-ink-muted">Checking your devices…</p>}

        {err && <p className="mx-2 mt-1 rounded-lg bg-orange-soft px-3 py-2 text-[12px] text-orange-deep">{err}</p>}

        <div className="mt-2 flex items-center justify-between border-t border-line px-2 pt-2">
          <label className="flex items-center gap-2 text-[12px] text-ink-soft">
            <input type="checkbox" checked={keep} onChange={e => setKeep(e.target.checked)} className="size-4 accent-[var(--color-blue)]" />
            Always open this way
          </label>
          <button type="button" onClick={onDetails} className="inline-flex items-center gap-1 rounded-pill px-2 py-1 text-[12px] text-ink-soft hover:bg-bubble hover:text-ink">
            <GearSix size={13} />
            Details
          </button>
        </div>
      </div>
    </div>
  )
}
