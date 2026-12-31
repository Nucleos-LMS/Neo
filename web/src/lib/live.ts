/**
 * Adapters between the live JSON API shapes and what the (mock-derived)
 * visual components expect. The components take `Person` objects and a
 * three-value status; the API gives us `source` strings, an `is_owner`
 * flag, and free-form status strings. These helpers bridge that gap
 * without changing the components' visual contract.
 */
import type { Person, AvatarColor } from './people'
import type { TaskStatus } from './api'

/** Map an arbitrary API status string onto the 3-state visual status the
 *  StatusCycler / status pills understand. */
export function normalizeStatus(status: TaskStatus | undefined): 'pending' | 'done' | 'idle' {
  const s = (status ?? '').toLowerCase()
  if (s === 'done' || s === 'complete' || s === 'completed' || s === 'closed') return 'done'
  if (s === 'idle' || s === 'waiting' || s === 'blocked' || s === 'paused') return 'idle'
  // pending / working / active / in_progress / open / anything else
  return 'pending'
}

const COLOR_CYCLE: AvatarColor[] = ['blue', 'green', 'orange', 'purple', 'pink', 'red', 'yellow']

/** Deterministic color from a string so the same person always gets the
 *  same avatar color across renders. */
function colorFor(seed: string): AvatarColor {
  let h = 0
  for (let i = 0; i < seed.length; i++) h = (h * 31 + seed.charCodeAt(i)) >>> 0
  return COLOR_CYCLE[h % COLOR_CYCLE.length]
}

function initialsFor(name: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean)
  if (parts.length === 0) return '?'
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase()
  return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase()
}

/** "jordan.example" -> "Jordan Example". Same heuristic ParticipantsRow uses
 *  inline for a participant email with no directory name on file — pulled out
 *  here so the @mention composer and mention-pill highlighter (which both
 *  need a display name from a bare email) share one implementation. */
export function labelFromEmail(email: string): string {
  const local = email.split('@')[0] || email
  return local
    .split(/[._-]+/)
    .filter(Boolean)
    .map(w => w.charAt(0).toUpperCase() + w.slice(1))
    .join(' ')
}

/** Build a display Person from a name (and optional id/email). Used when the
 *  API gives us a label/source rather than a full person record. */
export function personFromName(name: string, opts?: { id?: string; email?: string }): Person {
  const display = name || 'Unknown'
  return {
    id: opts?.id ?? `p_${display.toLowerCase().replace(/\s+/g, '_')}`,
    name: display,
    email: opts?.email ?? '',
    initials: initialsFor(display),
    color: colorFor(opts?.id ?? display),
  }
}

/** The current user ("the owner" / "you") as a display person. The product is
 *  multi-user, but the chat only ever renders the logged-in user's own
 *  messages on the right, so a generic "You" identity is sufficient here. */
export const CURRENT_USER: Person = {
  id: 'self',
  name: 'You',
  email: '',
  initials: 'Y',
  color: 'blue',
}

/** Lowercase a source string for display in the muted metadata line. */
// Friendly labels for message sources. "vulcan" is the internal app name —
// users see "Web".
const SOURCE_LABELS: Record<string, string> = {
  vulcan: 'Web',
}

export function sourceLabel(source: string | undefined): string | undefined {
  if (!source) return undefined
  const key = source.toLowerCase()
  return SOURCE_LABELS[key] ?? key
}

/** Relative "time since" for the task list, e.g. "2m ago", "3h ago", "Jun 24".
 *  Accepts epoch seconds (number or numeric string). Returns "" if missing. */
export function fmtRelative(value: string | number | null | undefined): string {
  if (value == null || value === '') return ''
  const secs = typeof value === 'number' ? value : Number(value)
  if (!Number.isFinite(secs) || secs <= 0) return ''
  const diff = Date.now() / 1000 - secs
  if (diff < 60) return 'just now'
  if (diff < 3600) return `${Math.round(diff / 60)}m ago`
  if (diff < 86400) return `${Math.round(diff / 3600)}h ago`
  if (diff < 7 * 86400) return `${Math.round(diff / 86400)}d ago`
  try {
    return new Date(secs * 1000).toLocaleDateString(undefined, {
      month: 'short',
      day: 'numeric',
    })
  } catch {
    return ''
  }
}

/** Format a message timestamp (epoch seconds) as a short local time, e.g.
 *  "9:08 PM" — with the DATE in front once the message is no longer from
 *  today ("Oct 13, 9:08 PM", or "Oct 13, 2025, 9:08 PM" in an earlier year).
 *  A bare clock time on a week-old message reads as today.
 *  Returns "" for missing/invalid values. */
export function fmtMsgTime(created_at: number | undefined): string {
  if (!created_at) return ''
  try {
    const d = new Date(created_at * 1000)
    const time = d.toLocaleTimeString(undefined, {
      hour: 'numeric',
      minute: '2-digit',
    })
    const now = new Date()
    if (d.toDateString() === now.toDateString()) return time
    const date = d.toLocaleDateString(undefined, {
      month: 'short',
      day: 'numeric',
      ...(d.getFullYear() === now.getFullYear() ? {} : { year: 'numeric' }),
    })
    return `${date}, ${time}`
  } catch {
    return ''
  }
}

/**
 * "The people on this thread just changed" — fired by anything that shares a
 * thread from inside the app so the header's ParticipantsRow re-reads the
 * list immediately.
 *
 * Why: approving a share card added the person server-side
 * and emailed them the link, but the shared-members chips kept showing the
 * pre-share list until the thread was reopened. ParticipantsRow fetches on
 * mount, and confirming a card doesn't remount it — so the UI quietly
 * disagreed with the server about who could read the thread. Same window
 * CustomEvent idiom as `echo-thread-reload`.
 */
export const PARTICIPANTS_CHANGED_EVENT = 'echo-participants-changed'

export function announceParticipantsChanged(taskNumber: number | string): void {
  window.dispatchEvent(
    new CustomEvent(PARTICIPANTS_CHANGED_EVENT, {
      detail: { taskNumber: String(taskNumber) },
    }),
  )
}
