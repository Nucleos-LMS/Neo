import { useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import { CaretRight } from '@phosphor-icons/react'
import { groupsForRole } from './panes'
import { useSettingsContext } from './SettingsLayout'
import { SettingsSearch } from './SettingsSearch'

/**
 * The /settings index. On a desktop the rail is the menu, so the index just
 * forwards to the first pane. On a phone this IS the menu — GitHub's
 * responsive settings model: a tappable list of panes, each pane screen
 * carrying a back link here.
 */
export function SettingsIndex() {
  const { isAdmin, publisher } = useSettingsContext()
  // Sampled once on mount: a mid-visit window resize shouldn't yank the user
  // off the menu they are reading.
  const [wide] = useState(() => window.matchMedia('(min-width: 768px)').matches)
  if (wide) return <Navigate to="/settings/general" replace />

  return (
    <nav aria-label="Settings sections" className="flex flex-col gap-5 md:hidden">
      <SettingsSearch isAdmin={isAdmin} publisher={publisher} />
      {groupsForRole(isAdmin, publisher).map(g => (
        <section key={g.id}>
          <p className="px-1 text-2xs font-semibold uppercase tracking-wide text-ink-muted">
            {g.title}
          </p>
          <div className="mt-1.5 overflow-hidden rounded-card border border-line bg-paper">
            {g.panes.map(p => (
              <Link
                key={p.slug}
                to={`/settings/${p.slug}`}
                className="flex items-center justify-between gap-3 border-b border-line px-4 py-3 transition-colors last:border-b-0 hover:bg-canvas"
              >
                <span className="min-w-0">
                  <span className="block text-[14px] font-medium text-ink">{p.label}</span>
                  <span className="block truncate text-2xs text-ink-muted">{p.blurb}</span>
                </span>
                <CaretRight size={14} weight="bold" className="shrink-0 text-ink-muted" />
              </Link>
            ))}
          </div>
        </section>
      ))}
    </nav>
  )
}
