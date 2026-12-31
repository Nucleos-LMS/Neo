import { useEffect, useState } from 'react'
import { neoLinkProps } from './LinkLongPress'
import { useLocation, useNavigate } from 'react-router-dom'
import clsx from 'clsx'
import {
  Bell,
  EnvelopeSimple,
  SlackLogo,
  MicrosoftTeamsLogo,
  DeviceMobile,
} from '@phosphor-icons/react'
import {
  getNotifications,
  markNotificationsRead,
  type NotificationRow,
} from '../lib/api'
import { kindStyle, openNotificationUrl, serverPage, toRouterPath } from '../lib/notificationKinds'
import { fmtRelative } from '../lib/live'
import { HeaderPopover, usePopoverAnchor } from './HeaderPopover'

// Live-feeling but not chatty: the bell polls faster than UpdateToast's 90s
// (it's meant to read as "basically live"), without hammering the server.
// Each poll also closes rows whose card was sent / promotion shipped /
// blocker answered (the server reconciles on read), so they drop out of the
// dropdown on their own.
const POLL_MS = 15_000

const CHANNEL_ICON: Record<string, typeof EnvelopeSimple> = {
  inapp: Bell,
  email: EnvelopeSimple,
  slack: SlackLogo,
  teams: MicrosoftTeamsLogo,
  imessage: DeviceMobile,
}

/**
 * The notification bell — lives in the app header next to the account menu.
 * Polls GET /api/notifications on an interval + on mount; opening it does
 * NOT mark everything read (only a tapped row, or the explicit "Mark all
 * read" action, do that — same behavior as the approved D11 mock).
 *
 * Lists UNREAD rows only (owner: "the read ones should remove
 * themselves from the notification lists"): a tapped row leaves the list at
 * once, and "Mark all read" empties it. History lives on /notifications.
 */
export function NotificationBell() {
  const [open, setOpen] = useState(false)
  const [rows, setRows] = useState<NotificationRow[]>([])
  const [unread, setUnread] = useState(0)
  const [loaded, setLoaded] = useState(false)
  const { btnRef, rect } = usePopoverAnchor(open)
  const navigate = useNavigate()
  const { pathname } = useLocation()

  // Backstop, not a duplicate of openRow()'s setOpen(false): the browser's
  // own Back/Forward buttons change the route without ever running openRow,
  // and /tasks/:taskNumber keeps the same TaskDetailShell/TaskListPage
  // instance across a param change — so a route change is the only signal
  // that reliably fires no matter how the navigation happened (the owner:
  // the dropdown was still open after opening a task and going
  // back).
  useEffect(() => {
    setOpen(false)
  }, [pathname])

  useEffect(() => {
    let stopped = false
    const load = () => {
      getNotifications(30, undefined, { state: 'unread' })
        .then(r => {
          if (stopped) return
          setRows(r.notifications ?? [])
          setUnread(r.unread_count ?? 0)
          setLoaded(true)
        })
        .catch(() => {
          // Keep the last-known state; the next poll corrects a transient miss.
        })
    }
    load()
    const iv = window.setInterval(load, POLL_MS)
    return () => {
      stopped = true
      window.clearInterval(iv)
    }
  }, [])

  // Dismissal (outside click + Escape) lives in HeaderPopover: its
  // click-catcher is portalled to <body>, so it actually covers the
  // viewport and swallows the closing click instead of letting it also hit
  // the page behind.

  const openRow = (n: NotificationRow) => {
    setOpen(false)
    // Optimistic remove: read = gone from the bell.
    setRows(prev => prev.filter(r => r.id !== n.id))
    if (n.read_at == null) {
      setUnread(u => Math.max(0, u - 1))
      markNotificationsRead([n.id]).catch(() => {})
    }
    if (n.url) openNotificationUrl(n.url, navigate)
  }

  const markAllRead = () => {
    if (unread === 0 && rows.length === 0) return
    setRows([])
    setUnread(0)
    markNotificationsRead().catch(() => {})
  }

  return (
    <div className="shrink-0">
      <button
        ref={btnRef}
        type="button"
        aria-label="Notifications"
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen(o => !o)}
        className={clsx(
          'relative flex h-9 w-9 items-center justify-center rounded-pill text-ink-muted transition hover:bg-bubble hover:text-ink sm:h-7 sm:w-7',
          open && 'bg-bubble text-ink',
        )}
      >
        <Bell size={16} weight={open ? 'fill' : 'bold'} />
        {unread > 0 && (
          <span className="absolute -right-0.5 -top-0.5 inline-flex h-4 min-w-4 items-center justify-center rounded-pill bg-red px-1 text-[10px] font-semibold leading-none text-on-red">
            {unread > 99 ? '99+' : unread}
          </span>
        )}
      </button>

      <HeaderPopover
        open={open}
        rect={rect}
        onClose={() => setOpen(false)}
        role="listbox"
        label="Notifications"
        className="max-h-[75vh] sm:max-h-[28rem] sm:w-[23rem]"
      >
        <div className="flex items-center justify-between border-b border-line px-4 py-2.5">
          <span className="text-[13px] font-semibold text-ink">Notifications</span>
          <button
            type="button"
            onClick={markAllRead}
            disabled={unread === 0 && rows.length === 0}
            className="text-2xs font-medium text-echo-deep hover:underline disabled:cursor-default disabled:text-ink-muted disabled:no-underline"
          >
            Mark all read
          </button>
        </div>

        {!loaded ? (
          <p className="px-4 py-6 text-center text-[13px] text-ink-muted">Loading…</p>
        ) : rows.length === 0 ? (
          <p className="px-4 py-6 text-center text-[13px] text-ink-muted">
            You're all caught up. Approvals, your reminders and anything blocked on you show up here.
          </p>
        ) : (
          <ul className="max-h-[22rem] divide-y divide-line overflow-y-auto">
            {rows.map(n => {
              const { Icon, bg, fg, label: kindLabel } = kindStyle(n.kind)
              const unreadRow = n.read_at == null
              return (
                <li key={n.id}>
                  <button
                    type="button"
                    onClick={() => openRow(n)}
                    {...(n.url && !serverPage(n.url) ? neoLinkProps(toRouterPath(n.url), n.title || undefined) : {})}
                    className={clsx(
                      'flex w-full items-start gap-2.5 px-4 py-3 text-left hover:bg-bubble/60',
                      unreadRow && 'bg-blue-soft/30',
                    )}
                  >
                    <span
                      title={kindLabel}
                      className={clsx('mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-pill', bg)}
                    >
                      <Icon size={14} weight="bold" className={fg} />
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-[13px] font-medium leading-snug text-ink">
                        {n.title}
                      </span>
                      {n.body && (
                        <span className="mt-0.5 block truncate text-[12px] leading-snug text-ink-muted">
                          {n.body}
                        </span>
                      )}
                      <span className="mt-1 flex items-center gap-2 text-2xs text-ink-muted">
                        <span className="tnum">{fmtRelative(n.created_at)}</span>
                        {n.task_number != null && (
                          <>
                            <span aria-hidden="true">·</span>
                            <span>Task #{n.task_number}</span>
                          </>
                        )}
                        {n.channels.length > 0 && (
                          <span className="ml-auto flex items-center gap-1">
                            {n.channels.map(ch => {
                              const ChIcon = CHANNEL_ICON[ch]
                              if (!ChIcon) return null
                              return (
                                <ChIcon
                                  key={ch}
                                  size={11}
                                  weight="bold"
                                  className="text-ink-muted/70"
                                  aria-label={`also sent via ${ch}`}
                                />
                              )
                            })}
                          </span>
                        )}
                      </span>
                    </span>
                    {unreadRow && <span className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-pill bg-blue" />}
                  </button>
                </li>
              )
            })}
          </ul>
        )}

        <div className="flex border-t border-line">
          <button
            type="button"
            onClick={() => {
              setOpen(false)
              navigate('/notifications')
            }}
            className="flex-1 px-4 py-2.5 text-center text-2xs font-medium text-echo-deep hover:underline"
          >
            View all
          </button>
          <button
            type="button"
            onClick={() => {
              setOpen(false)
              navigate('/settings/notifications')
            }}
            className="flex-1 border-l border-line px-4 py-2.5 text-center text-2xs font-medium text-echo-deep hover:underline"
          >
            Settings
          </button>
        </div>
      </HeaderPopover>
    </div>
  )
}
