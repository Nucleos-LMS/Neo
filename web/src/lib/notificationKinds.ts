/**
 * One look per notification type (Avery: "each of these should
 * have its own icon"). Shared by the bell and the /notifications page so the
 * two never disagree about what an amber seal or a red octagon means.
 */
import { Alarm, At, Bell, HandWaving, SealCheck, WarningOctagon } from '@phosphor-icons/react'
import type { NotificationKind, NotificationRow } from './api'

export type KindStyle = { Icon: typeof At; label: string; bg: string; fg: string }

export const KIND_STYLE: Record<string, KindStyle> = {
  approval: { Icon: SealCheck, label: 'Approvals', bg: 'bg-orange-soft', fg: 'text-orange-deep' },
  reminder: { Icon: Alarm, label: 'Reminders', bg: 'bg-purple-soft', fg: 'text-purple-deep' },
  blocked: { Icon: WarningOctagon, label: 'Blocked on you', bg: 'bg-red-soft', fg: 'text-red-deep' },
  mention: { Icon: At, label: 'Mentions', bg: 'bg-blue-soft', fg: 'text-blue-deep' },
  request: { Icon: HandWaving, label: 'Requests for you', bg: 'bg-green-soft', fg: 'text-green' },
}

const FALLBACK: KindStyle = { Icon: Bell, label: 'Other', bg: 'bg-bubble', fg: 'text-ink-muted' }

export function kindStyle(kind: NotificationKind): KindStyle {
  return KIND_STYLE[kind] ?? FALLBACK
}

/** Why a row closed, in words. */
const REASON_LABEL: Record<string, string> = {
  sent: 'sent',
  dismissed: 'dismissed',
  superseded: 'replaced by a newer draft',
  shipped: 'shipped',
  done: 'done',
  status: 'done',
  answered: 'you replied',
  seen: 'seen',
  stale: 'expired',
  gone: 'card removed',
  legacy: 'cleared',
  retired: 'cleared',
}

export function closedLabel(n: Pick<NotificationRow, 'resolved_at' | 'resolved_reason'>): string | null {
  if (!n.resolved_at) return null
  const why = REASON_LABEL[n.resolved_reason ?? ''] ?? n.resolved_reason ?? ''
  return why ? `Closed · ${why}` : 'Closed'
}

/** `n.url` is an ABSOLUTE link (`https://<host>/app/tasks/123`) so it also
 *  works in email/Slack; react-router wants the path under basename /app. */
export function toRouterPath(url: string): string {
  try {
    const u = new URL(url, window.location.origin)
    let path = u.pathname + u.search + u.hash
    if (path.startsWith('/app/')) path = path.slice(4)
    else if (path === '/app') path = '/'
    return path
  } catch {
    return url
  }
}

/** The path of a page the server draws itself (/approve/send/..., where a
 *  person answers a held send), or null for a link this app routes. The router
 *  would look for such a page under /app and show nothing. Only the path is
 *  used: Neo may be open under another of its names than the link carries. */
export function serverPage(url: string): string | null {
  try {
    const u = new URL(url, window.location.origin)
    return u.pathname.startsWith('/approve/') ? u.pathname + u.search + u.hash : null
  } catch {
    return null
  }
}

export function openNotificationUrl(
  url: string,
  navigate: (path: string) => void,
  load: (href: string) => void = href => window.location.assign(href),
): void {
  const page = serverPage(url)
  if (page) load(page)
  else navigate(toRouterPath(url))
}
