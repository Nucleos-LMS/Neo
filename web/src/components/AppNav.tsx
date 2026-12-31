import { NavLink, useLocation } from 'react-router-dom'
import clsx from 'clsx'
import { DotsNine, ListChecks, Robot, SquaresFour } from '@phosphor-icons/react'
import { LabsBadge, useLabsBots } from '../pages/bots'

/**
 * Top-level surface switcher. Home is the default (leftmost) surface; Files
 * folded into the in-app file views. Each tab carries an icon; on tight mobile
 * the icon stays and the label hides, so the bar never truncates.
 * Organization lives under Settings → Organization (account menu → Settings);
 * it no longer gets its own tab.
 */
// Home · Tasks · Apps (Tasks before Apps per Avery): "Skills & Apps" and "Connections" merged
// into one Apps grid. Skills is a built-in app and a connection is an
// external app, so the pages they open still count as being "in" Apps.
type Tab = { to: string; label: string; tour: string; Icon: typeof SquaresFour; end?: boolean; also?: string[]; labs?: boolean }
const TABS: Tab[] = [
  // Icons: Home is a dashboard of cards, Apps the app grid.
  { to: '/', label: 'Home', tour: 'home', Icon: SquaresFour, end: true },
  { to: '/tasks', label: 'Tasks', tour: 'tasks', Icon: ListChecks },
  { to: '/apps', label: 'Apps', tour: 'apps', Icon: DotsNine, also: ['/skills', '/integrations'] },
]

// Bots is a Labs tab: present only when GET /api/labs says labs_bots=true
// (fail closed, see pages/bots/labs.ts).
const BOTS_TAB: Tab = { to: '/bots', label: 'Bots', tour: 'bots', Icon: Robot, labs: true }

/** `compact`: icon-only tabs whatever the viewport. The task-list lane beside
 *  an open thread is ~260px on a desktop viewport, so the sm: labels made the
 *  tabs wide enough to draw over the bell. */
export function AppNav({ compact = false }: { compact?: boolean } = {}) {
  const { pathname } = useLocation()
  const labsBots = useLabsBots()
  const tabs = labsBots ? [...TABS, BOTS_TAB] : TABS
  return (
    // Phone: label hidden, so each tab is the SAME 36px square at the SAME
    // gap as every other header control — mixed paddings read as uneven
    // spacing. sm+ restores the labeled pills.
    <nav className={clsx('flex min-w-0 shrink items-center overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden', compact ? 'gap-1' : 'gap-2 sm:gap-0.5')}>
      {tabs.map(({ to, label, tour, Icon, end, also, labs }) => (
        <NavLink
          key={to}
          to={to}
          end={end}
          data-tour={`nav-${tour}`}
          className={({ isActive }) =>
            clsx(
              'relative flex shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-full text-[13px] font-medium transition',
              compact ? 'h-8 w-8' : 'h-9 w-9 sm:h-auto sm:w-auto sm:px-2.5 sm:py-1',
              isActive || (also ?? []).some(p => pathname.startsWith(p))
                ? 'bg-bubble text-ink'
                : 'text-ink-muted hover:text-ink',
            )
          }
        >
          <Icon size={15} weight="bold" />
          {compact ? <span className="sr-only">{label}</span> : <span className="hidden sm:inline">{label}</span>}
          {/* Labs marker: a dot on the icon-only tab (phone, lane), the
              word on the labelled pill (sm+). */}
          {labs && <span aria-hidden className={clsx('absolute right-0.5 top-0.5 size-1.5 rounded-full bg-purple', !compact && 'sm:hidden')} />}
          {labs && (compact ? <span className="sr-only">Labs</span> : <LabsBadge className="hidden sm:inline" />)}
        </NavLink>
      ))}
    </nav>
  )
}
