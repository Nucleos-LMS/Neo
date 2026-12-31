import { useEffect, useRef, useState } from 'react'
import { Link, NavLink, Outlet, useLocation, useNavigate, useOutletContext } from 'react-router-dom'
import { backLinkClick, canGoBack } from '../../lib/goBack'
import clsx from 'clsx'
import { CaretDown, CaretLeft } from '@phosphor-icons/react'
import { getMe, isAdminRole, getNeoUpdates } from '../../lib/api'
import { groupsForRole, paneForSlug } from './panes'
import { TopBar } from '../../components/TopBar'
import { SettingsSearch } from './SettingsSearch'
import { findSettingElement } from './settingEntries'

/**
 * Settings chrome: a collapsible left rail of groups, GitHub-style, with the
 * active pane in the content column.
 *
 * On a phone it works the way GitHub's responsive settings do:
 * /settings itself is the menu — a tappable list of panes — and
 * an open pane shows a back link to that menu. No rail, no dropdown.
 */

const RAIL_KEY = 'echo.settings.rail'
const COLLAPSED_KEY = 'echo.settings.collapsedGroups'

export type SettingsOutletContext = { isAdmin: boolean; publisher: boolean }

function useStickyBool(key: string, fallback: boolean) {
  const [v, setV] = useState<boolean>(() => {
    try {
      const raw = localStorage.getItem(key)
      return raw == null ? fallback : raw === '1'
    } catch { return fallback }
  })
  useEffect(() => {
    try { localStorage.setItem(key, v ? '1' : '0') } catch { /* private mode */ }
  }, [key, v])
  return [v, setV] as const
}

function useStickySet(key: string) {
  const [v, setV] = useState<Set<string>>(() => {
    try { return new Set(JSON.parse(localStorage.getItem(key) || '[]')) }
    catch { return new Set() }
  })
  useEffect(() => {
    try { localStorage.setItem(key, JSON.stringify([...v])) } catch { /* ignore */ }
  }, [key, v])
  return [v, setV] as const
}

export function SettingsLayout() {
  const { pathname, search } = useLocation()
  const navigate = useNavigate()
  const slug = pathname.replace(/^\/settings\/?/, '').split('/')[0] || ''
  const active = paneForSlug(slug)
  const [railOpen, setRailOpen] = useStickyBool(RAIL_KEY, true)
  const [collapsed, setCollapsed] = useStickySet(COLLAPSED_KEY)

  // Admin-only panes stay out of the nav until /api/me says otherwise — the
  // same gate the Org tab used (and the API 403s non-admins regardless).
  const [isAdmin, setIsAdmin] = useState(false)
  // Publisher panes (Fleet, Invites) appear only when the org setting is on;
  // the API 404s them otherwise, so a missing flag simply hides the rows.
  const [publisher, setPublisher] = useState(false)
  useEffect(() => {
    const ctrl = new AbortController()
    getMe(ctrl.signal)
      .then(me => {
        const admin = isAdminRole(me.role)
        setIsAdmin(admin)
        if (!admin) return
        return getNeoUpdates(ctrl.signal)
          .then(u => setPublisher(!!u.publisher_enabled))
          .catch(() => {})
      })
      .catch(() => {})
    return () => ctrl.abort()
  }, [])
  const groups = groupsForRole(isAdmin, publisher)

  // A search result lands as /settings/<pane>?find=<label>: once the pane has
  // rendered (it may still be loading), scroll to that setting and flash it.
  // Gives up quietly after a few seconds — the right pane is already open.
  const contentRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const label = new URLSearchParams(search).get('find')
    if (!label) return
    let tries = 0
    let flashed: HTMLElement | null = null
    const timer = window.setInterval(() => {
      const root = contentRef.current
      const el = root && findSettingElement(root, label)
      if (el) {
        window.clearInterval(timer)
        const target = el.closest<HTMLElement>('li') ?? el.closest<HTMLElement>('section') ?? el
        target.scrollIntoView({ block: 'center', behavior: 'smooth' })
        target.classList.remove('settings-search-hit')
        void target.offsetWidth // restart the animation on a repeat pick
        target.classList.add('settings-search-hit')
        flashed = target
        // Drop ?find so a reload doesn't flash again.
        navigate({ pathname, search: '' }, { replace: true })
      } else if (++tries > 40) {
        window.clearInterval(timer)
      }
    }, 100)
    return () => {
      window.clearInterval(timer)
      const f = flashed
      if (f) window.setTimeout(() => f.classList.remove('settings-search-hit'), 2400)
    }
  }, [pathname, search, navigate])

  const toggleGroup = (id: string) => setCollapsed(prev => {
    const next = new Set(prev)
    next.has(id) ? next.delete(id) : next.add(id)
    return next
  })

  const railLink = (to: string, label: string) => (
    <NavLink
      key={to}
      to={to}
      className={({ isActive }) => clsx(
        'block rounded-card px-3 py-1.5 text-[13px] transition-colors',
        isActive
          ? 'bg-paper font-medium text-ink shadow-[inset_2px_0_0_0_var(--color-echo-deep,#4b5fd6)]'
          : 'text-ink-soft hover:bg-paper hover:text-ink',
      )}
    >
      {label}
    </NavLink>
  )

  return (
    <main className="min-h-app bg-canvas text-ink">
      <TopBar title="Settings" />

      <div className="mx-auto flex max-w-[72rem] gap-8 px-4 py-6 sm:px-8">
        {/* Left rail — desktop. Collapsing keeps the page usable on a laptop
            split next to a thread, which is where the owner reads it. */}
        <nav
          aria-label="Settings sections"
          className={clsx(
            'hidden shrink-0 md:block',
            railOpen ? 'w-[13.5rem]' : 'w-9',
          )}
        >
          <button
            type="button"
            onClick={() => setRailOpen(o => !o)}
            aria-expanded={railOpen}
            className="mb-2 flex w-full items-center gap-1.5 rounded-card px-2 py-1.5 text-2xs font-semibold uppercase tracking-wide text-ink-muted transition-colors hover:bg-paper hover:text-ink"
          >
            <CaretLeft
              size={12} weight="bold"
              className={clsx('transition-transform', !railOpen && 'rotate-180')}
            />
            {railOpen && <span>Collapse</span>}
          </button>

          {railOpen && (
            <SettingsSearch isAdmin={isAdmin} publisher={publisher} className="mb-3" />
          )}

          {railOpen && groups.map(g => {
            const shut = collapsed.has(g.id)
            return (
              <div key={g.id} className="mb-3">
                <button
                  type="button"
                  onClick={() => toggleGroup(g.id)}
                  aria-expanded={!shut}
                  className="flex w-full items-center gap-1.5 rounded-card px-2 py-1 text-2xs font-semibold uppercase tracking-wide text-ink-muted transition-colors hover:text-ink"
                >
                  <CaretDown
                    size={11} weight="bold"
                    className={clsx('transition-transform', shut && '-rotate-90')}
                  />
                  {g.title}
                </button>
                {!shut && (
                  <div className="mt-1 flex flex-col gap-0.5">
                    {g.panes.map(p => railLink(`/settings/${p.slug}`, p.label))}
                  </div>
                )}
              </div>
            )
          })}
        </nav>

        <div ref={contentRef} className="min-w-0 flex-1">
          {/* Phone, inside a pane: the way back to the menu. The menu itself
              is the /settings index screen (SettingsIndex). */}
          {active && (
            <Link
              to="/settings"
              // Back = the page you came from (Apps → Build returns to
              // Apps); the /settings menu only when there's no history.
              onClick={backLinkClick(navigate)}
              className="mb-4 inline-flex items-center gap-1 text-[13px] font-medium text-ink-soft transition-colors hover:text-ink md:hidden"
            >
              <CaretLeft size={13} weight="bold" />
              {canGoBack() ? 'Back' : 'Settings'}
            </Link>
          )}

          <Outlet context={{ isAdmin, publisher } satisfies SettingsOutletContext} />
        </div>
      </div>
    </main>
  )
}

export function useSettingsContext(): SettingsOutletContext {
  return useOutletContext<SettingsOutletContext>()
}
