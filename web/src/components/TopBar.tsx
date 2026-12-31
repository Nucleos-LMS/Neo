import type { ReactNode } from 'react'
import clsx from 'clsx'
import { AccountMenu } from './AccountMenu'
import { NotificationBell } from './NotificationBell'
import { AppNav } from './AppNav'
import { RainbowRule } from './RainbowRule'

/**
 * THE top bar. Every screen renders this one component and never a sticky
 * <header> of its own.
 *
 * Why (Avery, "Lock"): ten pages each hand-built the same bar from
 * the same five parts, in three different orders and two widths. Lanes edited
 * one page at a time, so the bell was left on Home, right on Apps and Tasks,
 * the tabs sat wherever the title left room, and the page's own buttons
 * drifted with them. The parts are now slots with a fixed position:
 *
 *   left   AccountMenu · NotificationBell · lead (back link / app mark) · title · meta
 *   centre AppNav — the tabs are centred in the bar on every screen, whatever
 *          the title or the actions are wide
 *   right  actions — the page's own buttons (Refresh, Edit + Add app, New + Call)
 *
 * Same glass (the Tasks/Apps frost with the solid status-bar strip above it),
 * same width, same gaps, everywhere. A page that needs a second row (search,
 * filters) passes it as `children`; it renders under the control row at the
 * page's own width.
 *
 * The gate `neo/web/tests/test_top_bar_is_shared.py` fails if a page file
 * renders AccountMenu, NotificationBell or AppNav itself, or opens its own
 * sticky <header>. Change the order here, with that test, or not at all.
 */
export interface TopBarProps {
  /** The h1. Hidden on phone widths on every page, so the row never crowds. */
  title: ReactNode
  /** Runs the rainbow rule while the data on this screen is being fetched. */
  busy?: boolean
  /** Before the title: a back link, an app logo, a section glyph. */
  lead?: ReactNode
  /** Small muted text after the title ("12 files"). Desktop only. */
  meta?: ReactNode
  /** The page's own buttons. Pinned to the right edge. */
  actions?: ReactNode
  /** Narrow host (the task-list lane beside an open thread): icon-only tabs,
   *  no title, and the outer tracks never shrink below their content, so the
   *  tabs can't draw over the account menu and the bell. */
  compact?: boolean
  /** A second row under the controls (search, filters). */
  children?: ReactNode
}

export function TopBar({ title, busy = false, lead, meta, actions, compact = false, children }: TopBarProps) {
  return (
    <header
      data-top-bar=""
      className="glass-bar glass-frost sticky top-0 z-10 border-b border-line pt-[env(safe-area-inset-top)]"
    >
      {/* The OS status-bar strip is solid, not glass. */}
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-x-0 top-0 h-[env(safe-area-inset-top)] bg-canvas"
      />
      <RainbowRule active={busy} />
      <div className={clsx('glass-slab-top', children != null && 'border-b border-line')}>
        {/* Three tracks: the outer two share the leftover space equally, so
            the tabs sit at the bar's centre however wide the title or the
            actions are. The outer tracks may shrink to nothing (minmax 0);
            inside them the title truncates and the nav scrolls. */}
        <div
          data-top-bar-row=""
          className={clsx(
            'mx-auto grid max-w-[90rem] items-center gap-2 px-4 py-3',
            compact
              ? 'grid-cols-[minmax(min-content,1fr)_auto_minmax(0,1fr)]'
              : 'grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] sm:gap-3 sm:px-8',
          )}
        >
          <div data-top-bar-slot="left" className="flex min-w-0 items-center gap-2 sm:gap-3">
            <AccountMenu />
            <NotificationBell />
            {lead}
            <h1 className={clsx('min-w-0 truncate text-[18px] font-medium text-ink', compact ? 'sr-only' : 'hidden sm:block')}>{title}</h1>
            {!compact && meta != null && meta !== false && (
              <span className="hidden shrink-0 text-2xs text-ink-muted tnum sm:inline">{meta}</span>
            )}
          </div>
          <AppNav compact={compact} />
          <div data-top-bar-slot="actions" className="flex min-w-0 items-center justify-end gap-2 sm:gap-3">
            {actions}
          </div>
        </div>
      </div>
      {children}
    </header>
  )
}

/** The square icon button every page action uses when it is an icon. Same
 *  box as the tabs and the bell, so the row's rhythm never changes. */
export const TOP_BAR_ICON_BUTTON =
  'grid size-9 shrink-0 place-items-center rounded-full text-ink-muted transition-colors hover:bg-bubble hover:text-ink disabled:cursor-default disabled:opacity-60'

/** A primary pill action (New, Add app): icon-only square on phone, labelled on sm+. */
export const TOP_BAR_PRIMARY_PILL =
  'inline-flex h-9 w-9 shrink-0 items-center justify-center gap-1 whitespace-nowrap rounded-pill bg-ink text-2xs font-medium text-canvas transition hover:brightness-110 disabled:opacity-50 sm:h-auto sm:w-auto sm:px-3 sm:py-1.5'

/** A secondary pill action (Call, Edit). */
export const TOP_BAR_SECONDARY_PILL =
  'inline-flex h-9 w-9 shrink-0 items-center justify-center gap-1 whitespace-nowrap rounded-pill border border-line bg-surface text-2xs font-medium text-ink transition hover:border-ink disabled:opacity-50 sm:h-auto sm:w-auto sm:px-3 sm:py-1.5'

/** The back link that leads the title on in-app screens. */
export const TOP_BAR_LEAD_LINK =
  'grid size-8 shrink-0 place-items-center rounded-xl text-ink-soft hover:bg-bubble'
