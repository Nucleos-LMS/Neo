import { useKeepOnScreen } from '../lib/visibleArea'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import clsx from 'clsx'
import { Link, useNavigate } from 'react-router-dom'
import { Brain, Check, Desktop, DotsThree, GearSix, Hammer, LockKey, PencilSimple, Plus, SortAscending, SquaresFour, Storefront } from '@phosphor-icons/react'
import { AppStoreSheet } from '../components/AppStoreSheet'
import { TopBar, TOP_BAR_PRIMARY_PILL, TOP_BAR_SECONDARY_PILL } from '../components/TopBar'
import { AppLogo } from '../components/AppLogo'
import { OpenAppSheet, forgetTarget, launch, primaryRow, rememberedTarget } from '../components/OpenAppSheet'
import { useRefreshHandler } from '../lib/refresh'
import { useOptionalTabs } from '../lib/tabs'
import { usePaintState } from '../lib/paintCache'
import { useIconSrc } from '../lib/iconCache'
import { glassLogo } from '../lib/appLogo'
import { autoIcon } from '../lib/appIcon'
import { byLabel, cleanPins, pinId, splitPinned, togglePin } from '../lib/appPins'
import {
  getIntegrations, getMe, getSettings, getSkills, listOrgApps, listVault, updateSettings,
  type CatalogApp, type OrgApp, type VaultEntry,
} from '../lib/api'

/**
 * Apps — one grid for everything Neo can use.
 *
 * Replaces the two tabs "Skills & Apps" and "Connections". Three sections:
 *   Built in       — Skills, as a system app (opens /skills).
 *   Neo apps       — runtime app records that ship a surface (kind app/service).
 *   Connected apps — external services you're signed in to (the connection
 *                    catalog's connected/expired apps). Tap = OPEN it: the
 *                    "Where should this open?" sheet (this device / on Neo /
 *                    on one of your devices), or straight to a remembered
 *                    choice. Settings (/integrations?app=<id>) moved to the
 *                    long-press menu and Edit.
 * Tiles are icon-only. Everything that is not "open the app" — sharing,
 * Home card, permissions, about — lives behind Edit, and Edit only reaches
 * the apps you manage (owner, co-owner, super admin): the same rule the
 * settings page enforces.
 */

type Filter = 'all' | 'neo' | 'connected'

/** How the All view is laid out (Avery: "why isn't apps properly
 *  alphabetically sorted? add a sort button"). 'grouped' = Built in / Neo
 *  apps / Connected apps, each A-Z; 'az' = one A-Z list of everything, so
 *  Slack sits under S instead of 80 tiles down in the last section. The
 *  choice is remembered on this device. Pinned stays on top either way. */
export type AppsSort = 'grouped' | 'az'
const SORT_KEY = 'neo:apps-sort:v1'
function readSort(): AppsSort {
  try { return localStorage.getItem(SORT_KEY) === 'az' ? 'az' : 'grouped' } catch { return 'grouped' }
}

/** Built-in system apps: parts of Neo itself, opened as apps.
 *  Not editable — there is nothing to share or re-icon. */
// Build (Avery: "add build as an internal app") opens Settings >
// Build, the self-improvement and build-requests page ("for build it should
// open the settings build page I meant"), not a fresh build-an-app task.
const BUILT_IN: { key: string; label: string; to: string; Icon: typeof Brain; tone: string }[] = [
  { key: 'build', label: 'Build', to: '/settings/build', Icon: Hammer, tone: 'bg-orange-soft text-orange-deep' },
  { key: 'skills', label: 'Skills', to: '/skills', Icon: Brain, tone: 'bg-purple-soft text-purple-deep' },
  { key: 'vault', label: 'Vault', to: '/settings/vault', Icon: LockKey, tone: 'bg-green-soft text-green-deep' },
  { key: 'devices', label: 'Devices', to: '/settings/devices', Icon: Desktop, tone: 'bg-blue-soft text-blue-deep' },
  { key: 'settings', label: 'Settings', to: '/settings', Icon: GearSix, tone: 'bg-bubble text-ink-soft' },
]

function managesApp(app: OrgApp, me: { email?: string | null; role?: string | null } | null): boolean {
  if (!me?.email) return false
  const email = me.email.toLowerCase()
  return (app._owner ?? '').toLowerCase() === email
    || (app._owners ?? []).map(o => o.toLowerCase()).includes(email)
    || me.role === 'super_admin' || me.role === 'owner'
}

/** An internal app's tile. Its LOGO first (Avery: "it should be
 *  showing the logos") — the icon the app ships, else the one Neo drew for it —
 *  full-bleed like a phone icon. The glyph is only the fallback while a logo is
 *  still being drawn, or if the image fails to load. */
function NeoIcon({ app }: { app: OrgApp }) {
  const [broken, setBroken] = useState<string | null>(null)
  const logo = app._icon_url && broken !== app._icon_url ? glassLogo(app._icon_url) : null
  // From the paint cache as data when we have it: the first frame carries the
  // logo, no round trip (Avery: "it includes ... their icons").
  const src = useIconSrc(logo)
  if (logo && src) {
    return (
      <span className="grid size-full place-items-center overflow-hidden rounded-[22%]">
        <img src={src} alt="" draggable={false} className="size-full object-cover"
          onError={() => setBroken(app._icon_url ?? null)} />
      </span>
    )
  }
  const ic = autoIcon(app as OrgApp & { icon?: string })
  const base = clsx('app-glass-tint grid size-full place-items-center overflow-hidden rounded-[22%]', ic.tone)
  if (ic.kind === 'image') return <span className={base}><img src={ic.src} alt="" className="size-3/5 object-contain" /></span>
  if (ic.kind === 'emoji') return <span className={clsx(base, 'text-[28px]')}>{ic.text}</span>
  return <span className={base}><ic.Icon size={30} weight="duotone" /></span>
}

type MenuItem = { label: string; onClick?: () => void; disabled?: string }

/** One icon tile. The action menu opens three ways:
 *  long-press (touch), right-click, and on a mouse, a "..." button that
 *  appears on hover. The menu is a viewport-clamped popover portaled to
 *  <body>, so a tile at the screen edge or the bottom row can't clip it. */
function Tile({
  label, icon, onOpen, editing, editable, badge, menu,
}: {
  label: string
  icon: React.ReactNode
  onOpen: () => void
  editing: boolean
  editable: boolean
  badge?: 'warn' | null
  menu: MenuItem[]
}) {
  const [menuOpen, setMenuOpen] = useState(false)
  const [pos, setPos] = useState<{ left: number; top: number } | null>(null)
  const timer = useRef<number | null>(null)
  const longPressed = useRef(false)
  const anchorRef = useRef<HTMLSpanElement | null>(null)
  const menuRef = useRef<HTMLDivElement | null>(null)
  const dotsRef = useRef<HTMLButtonElement | null>(null)
  useKeepOnScreen(menuRef, menuOpen)
  const dimmed = editing && !editable

  useLayoutEffect(() => {
    if (!menuOpen) { setPos(null); return }
    const a = anchorRef.current?.getBoundingClientRect()
    const m = menuRef.current?.getBoundingClientRect()
    if (!a || !m) return
    const vw = window.innerWidth, vh = window.innerHeight, gap = 6, edge = 8
    const left = Math.min(Math.max(a.left + a.width / 2 - m.width / 2, edge), Math.max(edge, vw - m.width - edge))
    let top = a.bottom + gap
    if (top + m.height > vh - edge) top = Math.max(edge, a.top - m.height - gap)
    setPos({ left, top })
  }, [menuOpen, menu.length])

  useEffect(() => {
    if (!menuOpen) return
    const inside = (t: EventTarget | null) =>
      t instanceof Node && (!!menuRef.current?.contains(t) || !!dotsRef.current?.contains(t))
    const onDown = (e: Event) => { if (!inside(e.target)) setMenuOpen(false) }
    const close = () => setMenuOpen(false)
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setMenuOpen(false) }
    window.addEventListener('pointerdown', onDown)
    window.addEventListener('scroll', close, true)
    window.addEventListener('resize', close)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('pointerdown', onDown)
      window.removeEventListener('scroll', close, true)
      window.removeEventListener('resize', close)
      window.removeEventListener('keydown', onKey)
    }
  }, [menuOpen])

  const clearTimer = () => { if (timer.current) { window.clearTimeout(timer.current); timer.current = null } }

  return (
    <li className="group/tile relative flex flex-col items-center">
      <button
        type="button"
        disabled={dimmed}
        onClick={() => { if (longPressed.current) { longPressed.current = false; return } onOpen() }}
        onContextMenu={e => { e.preventDefault(); setMenuOpen(true) }}
        onPointerDown={() => {
          longPressed.current = false
          clearTimer()
          timer.current = window.setTimeout(() => { longPressed.current = true; setMenuOpen(true) }, 500)
        }}
        onPointerUp={clearTimer}
        onPointerLeave={clearTimer}
        onPointerCancel={clearTimer}
        aria-label={editing && editable ? `Edit ${label}` : label}
        aria-haspopup="menu"
        title={label}
        className={clsx(
          'group flex w-full flex-col items-center gap-1.5 rounded-2xl p-1.5 text-center transition [-webkit-touch-callout:none] select-none',
          dimmed ? 'cursor-not-allowed opacity-35' : 'hover:bg-bubble/60',
        )}
      >
        <span
          ref={anchorRef}
          className={clsx(
            'app-glass relative block size-14 sm:size-16',
            editing && editable && 'animate-[apps-jiggle_0.28s_ease-in-out_infinite_alternate]',
          )}
        >
          {icon}
          {badge === 'warn' && !editing && (
            <span className="absolute -right-1 -top-1 grid size-5 place-items-center rounded-full bg-orange text-[11px] font-bold text-on-orange ring-2 ring-canvas">!</span>
          )}
          {editing && editable && (
            <span className="absolute -right-1.5 -top-1.5 grid size-6 place-items-center rounded-full bg-ink text-canvas ring-2 ring-canvas">
              <PencilSimple size={12} weight="bold" />
            </span>
          )}
        </span>
        <span className="line-clamp-2 w-full break-words text-[12px] leading-tight text-ink-soft">{label}</span>
      </button>
      {/* Mouse/trackpad only: the "..." menu button shows on hover (and on
          keyboard focus). Touch devices have no hover; they long-press. */}
      {!editing && (
        <button
          ref={dotsRef}
          type="button"
          data-testid="tile-dots"
          aria-label={`More options for ${label}`}
          aria-haspopup="menu"
          aria-expanded={menuOpen}
          onClick={() => setMenuOpen(v => !v)}
          className={clsx(
            'absolute left-1/2 top-0 z-10 ml-3.5 hidden size-7 sm:ml-[18px] place-items-center rounded-full border border-line bg-surface/95 text-ink shadow-soft transition',
            '[@media(hover:hover)_and_(pointer:fine)]:grid',
            menuOpen ? 'opacity-100' : 'opacity-0 focus-visible:opacity-100 group-hover/tile:opacity-100',
          )}
        >
          <DotsThree size={16} weight="bold" />
        </button>
      )}
      {menuOpen && createPortal(
        <div
          ref={menuRef}
          role="menu"
          aria-label={label}
          style={pos ? { left: pos.left, top: pos.top } : { left: 0, top: 0, visibility: 'hidden' }}
          className="fixed z-50 w-48 overflow-hidden rounded-xl border border-line bg-surface py-1 shadow-lift"
        >
          <p className="truncate px-3 pb-1 pt-1.5 text-2xs font-medium uppercase tracking-wide text-ink-muted">{label}</p>
          {menu.map(m => (
            <button
              key={m.label}
              type="button"
              role="menuitem"
              disabled={!!m.disabled}
              onClick={() => { setMenuOpen(false); m.onClick?.() }}
              className="block w-full px-3 py-2 text-left text-[13px] text-ink enabled:hover:bg-bubble disabled:text-ink-muted"
            >
              {m.label}
              {m.disabled && <span className="block text-2xs text-ink-muted">{m.disabled}</span>}
            </button>
          ))}
        </div>,
        document.body,
      )}
    </li>
  )
}

/** Everything a tile needs, so a tile renders the same in its own section
 *  and in Pinned. `pin` is its stable pin id (lib/appPins). */
type TileSpec = {
  pin: string
  label: string
  icon: React.ReactNode
  onOpen: () => void
  editable: boolean
  badge?: 'warn' | null
  menu: MenuItem[]
}

function Grid({ tiles, editing }: { tiles: TileSpec[]; editing: boolean }) {
  return (
    <ul className="mt-2 grid grid-cols-4 gap-x-2 gap-y-3 sm:grid-cols-6 lg:grid-cols-8">
      {tiles.map(t => (
        <Tile
          key={t.pin}
          label={t.label}
          icon={t.icon}
          onOpen={t.onOpen}
          editing={editing}
          editable={t.editable}
          badge={t.badge}
          menu={t.menu}
        />
      ))}
    </ul>
  )
}

function Section({ title, count, children }: { title: string; count?: number; children: React.ReactNode }) {
  return (
    <section className="mt-6 first:mt-2">
      <h2 className="flex items-center gap-2 px-1 text-[12px] font-medium uppercase tracking-wide text-ink-muted">
        {title}
        {count != null && <span className="tnum text-ink-muted/70">{count}</span>}
      </h2>
      <ul className="mt-2 grid grid-cols-4 gap-x-2 gap-y-3 sm:grid-cols-6 lg:grid-cols-8">{children}</ul>
    </section>
  )
}

export function AppsPage() {
  const navigate = useNavigate()
  // Paint from the last state since login (lib/paintCache): the grid is
  // tappable on the first frame, and the fetch below replaces it in place.
  const [apps, setApps] = usePaintState<OrgApp[] | null>('apps:neo', null)
  const [catalog, setCatalog] = usePaintState<CatalogApp[] | null>('apps:catalog', null)
  const [skillsOn, setSkillsOn] = usePaintState<number | null>('apps:skillsOn', null)
  const [me, setMe] = usePaintState<{ email?: string | null; role?: string | null } | null>('apps:me', null)
  const [filter, setFilter] = useState<Filter>('all')
  const [sort, setSortState] = useState<AppsSort>(readSort)
  const setSort = (v: AppsSort) => {
    setSortState(v)
    try { localStorage.setItem(SORT_KEY, v) } catch { /* private mode: session-only */ }
  }
  const [editing, setEditing] = useState(false)
  const [showArchived, setShowArchived] = useState(false)
  const [storeOpen, setStoreOpen] = useState(false)
  const [sheet, setSheet] = useState<CatalogApp | null>(null)
  // Pinned apps: stored in user settings, painted from last state.
  const [pins, setPins] = usePaintState<string[]>('apps:pins', [])
  const pinsRef = useRef<string[]>(pins ?? [])
  pinsRef.current = pins ?? []
  // Pinned vault entries (vault:<id>). Labels are fetched only
  // when something is pinned, and kept in memory (never the paint cache).
  const [vaultEntries, setVaultEntries] = useState<VaultEntry[]>([])
  const hasVaultPin = (pins ?? []).some(p => p.startsWith('vault:'))
  useEffect(() => {
    if (!hasVaultPin) return
    const ctrl = new AbortController()
    listVault(ctrl.signal).then(r => setVaultEntries(r.entries)).catch(() => {})
    return () => ctrl.abort()
  }, [hasVaultPin])

  useEffect(() => { document.title = 'Apps' }, [])

  const load = useCallback((signal?: AbortSignal) => {
    // Same filter the old gallery used: an "app" is anything that ships a
    // surface (kind app OR service). Everything else is a connection.
    // A failed load KEEPS the last view (Avery: "I still see zero
    // external apps" - a load during a Neo restart wrote [] over both lists,
    // and the paint cache then kept showing nothing). Empty only when there
    // was never anything to show. A catalog with no apps array is a failed
    // load too, not an empty org.
    listOrgApps(signal, { strict: true })
      .then(rows => setApps(rows.filter(a => a.kind === 'app' || a.kind === 'service')))
      .catch(() => { if (!signal?.aborted) setApps(prev => prev ?? []) })
    getIntegrations(signal)
      .then(d => {
        const rows = d.catalog?.apps
        setCatalog(prev => (Array.isArray(rows) ? rows : prev ?? []))
      })
      .catch(() => { if (!signal?.aborted) setCatalog(prev => prev ?? []) })
    getSkills(signal)
      .then(r => setSkillsOn(r.skills.filter(s => s.enabled).length))
      .catch(() => setSkillsOn(null))
    getMe(signal).then(r => setMe({ email: r.email, role: r.role })).catch(() => {})
    getSettings(signal).then(r => setPins(cleanPins(r.settings.pinned_apps))).catch(() => {})
  }, [])

  // Optimistic: the tile moves now; the server's validated list wins after,
  // and a failed save puts the old list back.
  const toggle = (id: string) => {
    const prev = pinsRef.current
    const next = togglePin(prev, id)
    pinsRef.current = next
    setPins(next)
    updateSettings({ pinned_apps: next })
      .then(r => { if (pinsRef.current === next) setPins(cleanPins(r.settings.pinned_apps)) })
      .catch(() => { if (pinsRef.current === next) { pinsRef.current = prev; setPins(prev) } })
  }
  const pinItem = (id: string): MenuItem =>
    (pins ?? []).includes(id)
      ? { label: 'Unpin', onClick: () => toggle(id) }
      : { label: 'Pin to top', onClick: () => toggle(id) }

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal)
    return () => ctrl.abort()
  }, [load])
  useRefreshHandler(() => load())

  const live = useMemo(() => (apps ?? []).filter(a => !a._archived), [apps])
  const archived = useMemo(() => (apps ?? []).filter(a => !!a._archived), [apps])
  const neoShown = showArchived ? archived : live
  // "Connected" = something is actually signed in, or was and needs a
  // reconnect. Apps you haven't connected live under + Add app.
  // A Neo app that also has a connection row (sample_app, device_lab…)
  // shows once, as the Neo app.
  const connected = useMemo(() => {
    const neo = new Set((apps ?? []).map(a => a.slug))
    return (catalog ?? []).filter(c => !neo.has(c.id)
      && (c.status === 'connected' || c.status === 'expired' || c.connected > 0))
  }, [catalog, apps])
  const needsAttention = connected.filter(c => c.status === 'expired')
  const anyEditable = live.some(a => managesApp(a, me)) || archived.some(a => managesApp(a, me))

  const openNeo = (a: OrgApp) => {
    if (editing) return navigate(`/apps/${encodeURIComponent(a.slug)}/settings`)
    navigate(a._has_ui ? `/apps/${encodeURIComponent(a.slug)}` : `/apps/${encodeURIComponent(a.slug)}/settings`)
  }
  const openBuiltIn = (b: (typeof BUILT_IN)[number]) => navigate(b.to)
  // Long-press / right-click on a tile -> "Open in new tab" (Avery:
  // tried to open the Build app in a new tab from here).
  const tabs = useOptionalTabs()
  const newTabItem = (path: string): MenuItem[] =>
    tabs ? [{ label: 'Open in new tab', onClick: () => tabs.openInNewTab(path) }] : []
  const connDetails = (c: CatalogApp) => navigate(`/integrations?app=${encodeURIComponent(c.id)}`)
  // Tap = open. A remembered choice runs straight away; if
  // it fails (device asleep, no URL) the sheet opens so the tap isn't lost.
  const openConn = (c: CatalogApp) => {
    if (editing) return connDetails(c)
    const t = rememberedTarget(c.id)
    if (!t) return setSheet(c)
    void launch(c, t).then(err => { if (err) setSheet(c) })
  }

  // ---- tile specs ------------------------------------------------------
  const builtinTiles: TileSpec[] = BUILT_IN.map(b => {
    const id = pinId('builtin', b.key)
    return {
      pin: id,
      label: b.label,
      icon: <span className={clsx('app-glass-tint grid size-full place-items-center rounded-[22%]', b.tone)}><b.Icon size={30} weight="duotone" /></span>,
      onOpen: () => openBuiltIn(b),
      editable: false,
      menu: [
        { label: b.key === 'skills' && skillsOn != null ? `Open (${skillsOn} on)` : 'Open', onClick: () => openBuiltIn(b) },
        ...newTabItem(b.to),
        pinItem(id),
        { label: 'Edit…', disabled: 'Built in to Neo' },
      ],
    }
  })
  const neoTile = (a: OrgApp, pinnable: boolean): TileSpec => {
    const editable = managesApp(a, me)
    const id = pinId('neo', a.slug)
    return {
      pin: id,
      label: a.display_name || a.slug,
      icon: <NeoIcon app={a} />,
      onOpen: () => openNeo(a),
      editable,
      menu: [
        ...(a._has_ui ? [{ label: 'Open', onClick: () => navigate(`/apps/${encodeURIComponent(a.slug)}`) }] : []),
        ...newTabItem(a._has_ui ? `/apps/${encodeURIComponent(a.slug)}` : `/apps/${encodeURIComponent(a.slug)}/settings`),
        ...(pinnable ? [pinItem(id)] : []),
        editable
          ? { label: 'Edit…', onClick: () => navigate(`/apps/${encodeURIComponent(a.slug)}/settings`) }
          : { label: 'Details…', onClick: () => navigate(`/apps/${encodeURIComponent(a.slug)}/settings`) },
      ],
    }
  }
  const neoTiles = neoShown.map(a => neoTile(a, !showArchived))
  const connTiles: TileSpec[] = connected.map(c => {
    const id = pinId('conn', c.id)
    return {
      pin: id,
      label: c.name,
      icon: (
        <span className="block size-full [&>span]:!size-full [&>span]:!rounded-[22%] [&>span]:!bg-transparent [&>span]:!shadow-none [&>span]:!ring-0 [&_img]:!size-3/5">
          <AppLogo slug={c.icon || c.id} name={c.name} iconUrl={primaryRow(c)?.icon_url} />
        </span>
      ),
      onOpen: () => openConn(c),
      // Connection settings are per-person (your own account), so you can
      // always open your connection's details.
      editable: true,
      badge: c.status === 'expired' ? 'warn' : null,
      menu: [
        { label: 'Open…', onClick: () => setSheet(c) },
        pinItem(id),
        { label: c.status === 'expired' ? 'Reconnect…' : 'Details…', onClick: () => connDetails(c) },
        ...(rememberedTarget(c.id) ? [{ label: 'Ask where to open', onClick: () => { forgetTarget(c.id); setSheet(c) } }] : []),
      ],
    }
  })
  // A connection pinned from the Connections page before it is connected
  // (Avery: "make connection cards pinnable") shows in Pinned
  // only, and opens its details page, where Connect is.
  const connectedIds = new Set(connected.map(c => c.id))
  const neoSlugs = new Set((apps ?? []).map(a => a.slug))
  const pendingConnTiles: TileSpec[] = (catalog ?? [])
    .filter(c => !connectedIds.has(c.id) && !neoSlugs.has(c.id)
      && (pins ?? []).includes(pinId('conn', c.id)))
    .map(c => {
      const id = pinId('conn', c.id)
      return {
        pin: id,
        label: c.name,
        icon: (
          <span className="block size-full opacity-60 [&>span]:!size-full [&>span]:!rounded-[22%] [&>span]:!bg-transparent [&>span]:!shadow-none [&>span]:!ring-0 [&_img]:!size-3/5">
            <AppLogo slug={c.icon || c.id} name={c.name} iconUrl={primaryRow(c)?.icon_url} />
          </span>
        ),
        onOpen: () => connDetails(c),
        editable: true,
        badge: 'warn',
        menu: [
          { label: c.status === 'expired' ? 'Reconnect…' : 'Connect…', onClick: () => connDetails(c) },
          pinItem(id),
        ],
      }
    })
  // Vault entries only ever show as pins: the Vault app is the full list.
  const vaultTiles: TileSpec[] = vaultEntries
    .filter(v => (pins ?? []).includes(pinId('vault', String(v.id))))
    .map(v => {
      const id = pinId('vault', String(v.id))
      const to = `/settings/vault/${encodeURIComponent(String(v.id))}`
      return {
        pin: id,
        label: v.label,
        icon: <span className="app-glass-tint grid size-full place-items-center rounded-[22%] bg-green-soft text-green-deep"><LockKey size={30} weight="duotone" /></span>,
        onOpen: () => navigate(to),
        editable: false,
        menu: [
          { label: 'Open', onClick: () => navigate(to) },
          ...newTabItem(to),
          pinItem(id),
        ],
      }
    })
  // A-Z inside every section (Avery: "let's organize apps
  // alphabetically"). Case- and accent-insensitive, numbers in number order.
  // Pinned keeps the order you pinned in; that order is yours.
  builtinTiles.sort(byLabel)
  neoTiles.sort(byLabel)
  connTiles.sort(byLabel)
  // Pinned is the TOP section of the All view, in pin order; a pinned tile
  // leaves its own section there. The Neo apps / Connected filters still
  // show every tile of their kind (pinned or not), with no Pinned section.
  const pinsOn = filter === 'all' && !showArchived
  const split = pinsOn
    ? splitPinned([...builtinTiles, ...neoTiles, ...connTiles, ...pendingConnTiles, ...vaultTiles], pins ?? [])
    : { pinned: [] as TileSpec[], rest: [...builtinTiles, ...neoTiles, ...connTiles] }
  const pinnedTiles = split.pinned
  const restSet = new Set(split.rest.map(t => t.pin))
  const builtinRest = builtinTiles.filter(t => restSet.has(t.pin))
  const neoRest = neoTiles.filter(t => restSet.has(t.pin))
  const connRest = connTiles.filter(t => restSet.has(t.pin))
  // One flat A-Z list: only for the All view (the Neo apps / Connected
  // filters are a single section already) and never for Archived.
  const flat = sort === 'az' && filter === 'all' && !showArchived
  const allRest = flat ? [...builtinRest, ...neoRest, ...connRest].sort(byLabel) : []

  const chip = (f: Filter, text: string) => (
    <button
      type="button"
      onClick={() => setFilter(f)}
      className={clsx(
        'rounded-pill px-3 py-1 text-[13px] font-medium transition',
        filter === f ? 'bg-ink text-canvas' : 'border border-line text-ink-soft hover:text-ink',
      )}
    >
      {text}
    </button>
  )

  return (
    // Backdrop: the thread's ocean-topo chart plus three soft colour glows
    // (Avery: tried topo-only, "go back ... I like the one with the
    // more colors"). Both are FIXED layers so the glass tiles scroll over a
    // static background ("the glass moves over the static background. That's
    // the whole point"); a fixed div, not background-attachment: fixed, which
    // iOS Safari ignores. `isolate` keeps the -z-10 layers inside main.
    <main className="isolate relative min-h-app text-ink">
      <div aria-hidden className="ocean-topo pointer-events-none fixed inset-0 -z-10" />
      <div aria-hidden className="apps-aurora pointer-events-none fixed inset-0 -z-10 overflow-hidden">
        <span /><span /><span />
      </div>
      {storeOpen && <AppStoreSheet onClose={() => setStoreOpen(false)} />}
      <style>{'@keyframes apps-jiggle{from{transform:rotate(-1.6deg)}to{transform:rotate(1.6deg)}}'}</style>
      {/* Same frosted nav slab as Tasks (Avery: "this menu doesn't
          render right"). It was .edge-solid, which iOS paints as a flat navy
          block with a hard cut across the tiles, and the bell sat LEFT of the
          nav, so the tabs jumped sideways between Tasks and Apps. */}
      <TopBar
        title="Apps"
        actions={
          <>
            {anyEditable && (
              <button
                type="button"
                onClick={() => setEditing(v => !v)}
                aria-label={editing ? 'Done editing' : 'Edit apps'}
                aria-pressed={editing}
                className={clsx(TOP_BAR_SECONDARY_PILL, editing && 'border-blue bg-blue text-on-blue hover:border-blue')}
              >
                {editing ? <Check size={13} weight="bold" /> : <PencilSimple size={13} weight="bold" />}
                <span className="hidden sm:inline">{editing ? 'Done' : 'Edit'}</span>
              </button>
            )}
            <button
              type="button"
              onClick={() => setStoreOpen(true)}
              aria-label="App Store"
              className={TOP_BAR_SECONDARY_PILL}
            >
              <Storefront size={13} weight="bold" />
              <span className="hidden sm:inline">App Store</span>
            </button>
            <Link to="/integrations" aria-label="Add app" className={TOP_BAR_PRIMARY_PILL}>
              <Plus size={13} weight="bold" />
              <span className="hidden sm:inline">Add app</span>
            </Link>
          </>
        }
      />

      <div className="mx-auto max-w-[64rem] px-4 pb-16 pt-4 sm:px-8">
        <div className="flex flex-wrap items-center gap-2">
          {chip('all', 'All')}
          {chip('neo', 'Neo apps')}
          {chip('connected', 'Connected')}
          <button
            type="button"
            onClick={() => setSort(sort === 'az' ? 'grouped' : 'az')}
            aria-label={sort === 'az' ? 'Sort: A to Z. Switch to grouped by type' : 'Sort: grouped by type. Switch to A to Z'}
            title={sort === 'az' ? 'Showing one A-Z list' : 'Showing apps grouped by type'}
            className="ml-auto inline-flex items-center gap-1.5 rounded-pill border border-line px-3 py-1 text-[13px] font-medium text-ink-soft transition hover:text-ink"
          >
            {sort === 'az' ? <SortAscending size={14} weight="bold" /> : <SquaresFour size={14} weight="bold" />}
            {sort === 'az' ? 'A–Z' : 'By type'}
          </button>
        </div>

        {editing && (
          <p className="mt-3 rounded-xl bg-bubble px-3 py-2 text-[12px] text-ink-soft">
            Tap an app to edit its sharing, Home card and details. Faded apps are ones only their owner can edit.
          </p>
        )}
        {!editing && needsAttention.length > 0 && filter !== 'neo' && (
          <button
            type="button"
            onClick={() => connDetails(needsAttention[0])}
            className="mt-3 flex w-full items-center gap-2 rounded-xl bg-orange-soft px-3 py-2 text-left text-[13px] text-orange-deep"
          >
            <span className="grid size-5 place-items-center rounded-full bg-orange text-[11px] font-bold text-on-orange">!</span>
            {needsAttention.length === 1
              ? `${needsAttention[0].name} needs you to reconnect.`
              : `${needsAttention.length} connected apps need you to reconnect.`}
          </button>
        )}

        {pinnedTiles.length > 0 && (
          <Section title="Pinned" count={pinnedTiles.length}>
            {pinnedTiles.map(t => (
              <Tile key={t.pin} label={t.label} icon={t.icon} onOpen={t.onOpen} editing={editing}
                editable={t.editable} badge={t.badge} menu={t.menu} />
            ))}
          </Section>
        )}

        {flat && (
          <section className="mt-6">
            <h2 className="flex items-center gap-2 px-1 text-[12px] font-medium uppercase tracking-wide text-ink-muted">
              All apps
              {apps && catalog && <span className="tnum text-ink-muted/70">{allRest.length}</span>}
              {archived.length > 0 && (
                <button
                  type="button"
                  onClick={() => setShowArchived(true)}
                  className="ml-auto rounded-pill border border-line px-2 py-0.5 text-2xs font-medium normal-case tracking-normal text-ink-muted hover:text-ink"
                >
                  {`Archived (${archived.length})`}
                </button>
              )}
            </h2>
            {!apps || !catalog ? (
              <p className="py-4 text-[13px] text-ink-muted">Loading…</p>
            ) : (
              <Grid tiles={allRest} editing={editing} />
            )}
          </section>
        )}

        {!flat && filter === 'all' && !showArchived && builtinRest.length > 0 && (
          <Section title="Built in">
            {builtinRest.map(t => (
              <Tile key={t.pin} label={t.label} icon={t.icon} onOpen={t.onOpen} editing={editing}
                editable={t.editable} badge={t.badge} menu={t.menu} />
            ))}
          </Section>
        )}

        {!flat && filter !== 'connected' && !(neoRest.length === 0 && neoTiles.length > 0) && (
          <section className="mt-6">
            <h2 className="flex items-center gap-2 px-1 text-[12px] font-medium uppercase tracking-wide text-ink-muted">
              {showArchived ? 'Archived Neo apps' : 'Neo apps'}
              {apps && <span className="tnum text-ink-muted/70">{neoRest.length}</span>}
              {archived.length > 0 && (
                <button
                  type="button"
                  onClick={() => setShowArchived(v => !v)}
                  className="ml-auto rounded-pill border border-line px-2 py-0.5 text-2xs font-medium normal-case tracking-normal text-ink-muted hover:text-ink"
                >
                  {showArchived ? 'Back to apps' : `Archived (${archived.length})`}
                </button>
              )}
            </h2>
            {!apps ? (
              <p className="py-4 text-[13px] text-ink-muted">Loading…</p>
            ) : neoShown.length === 0 ? (
              <p className="py-4 text-[13px] text-ink-muted">
                {showArchived ? 'Nothing archived.' : 'No Neo apps yet. Use Add app to build one.'}
              </p>
            ) : (
              <Grid tiles={neoRest} editing={editing} />
            )}
          </section>
        )}

        {!flat && filter !== 'neo' && !showArchived && !(connRest.length === 0 && connTiles.length > 0) && (
          <section className="mt-6">
            <h2 className="flex items-center gap-2 px-1 text-[12px] font-medium uppercase tracking-wide text-ink-muted">
              Connected apps
              {catalog && <span className="tnum text-ink-muted/70">{connRest.length}</span>}
            </h2>
            {!catalog ? (
              <p className="py-4 text-[13px] text-ink-muted">Loading…</p>
            ) : connected.length === 0 ? (
              <p className="py-4 text-[13px] text-ink-muted">Nothing connected yet. Use Add app to connect one.</p>
            ) : (
              <Grid tiles={connRest} editing={editing} />
            )}
          </section>
        )}
      </div>
      {sheet && (
        <OpenAppSheet
          app={sheet}
          onClose={() => setSheet(null)}
          onDetails={() => { const c = sheet; setSheet(null); connDetails(c) }}
        />
      )}
    </main>
  )
}
