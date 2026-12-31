import clsx from 'clsx'
import { UsersThree } from '@phosphor-icons/react'
import type { TaskShare } from '../lib/api'

/**
 * "Shared with" chip for the task-list meta row: a people icon,
 * overlapping initials avatars for the first few sharees and "+N" for the
 * rest. The title/aria-label lists every email. Renders nothing when the
 * thread isn't shared with anyone.
 *
 * Sized to the meta row's 11px icons so it sits in line with #, time, the
 * message count and the cost on a 390px phone without making the row taller.
 */

/** Avatars shown before the rest collapse into "+N" (below sm: PHONE_AVATARS). */
export const SHARE_AVATARS = 3
export const PHONE_AVATARS = 2

const MORE =
  'relative h-[18px] min-w-[18px] shrink-0 items-center justify-center rounded-full bg-line2 px-1 ' +
  'text-[8px] font-semibold leading-none text-ink ring-[1.5px] ring-canvas'

// Accent fills paired with their own AA label colour (never text-white on a
// fill — it is not theme-aware); picked by a stable hash of the email so a
// person keeps their colour across rows.
const BG = [
  'bg-blue text-on-blue',
  'bg-purple text-on-purple',
  'bg-green text-on-green',
  'bg-orange text-on-orange',
  'bg-teal text-on-teal',
  'bg-red text-on-red',
]

function hash(s: string): number {
  let h = 0
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0
  return Math.abs(h)
}

/** Client fallback (the server normally sends `initials`): first + last word
 *  of the name, else the email local part split on . _ - (any +tag dropped). */
export function shareInitials(email: string, name?: string | null): string {
  let words = (name || '').trim().split(/\s+/).filter(Boolean)
  if (!words.length) {
    const local = (email || '').split('@')[0].split('+')[0]
    words = local.split(/[._-]+/).filter(Boolean)
  }
  const alnum = words.filter(w => /^[\p{L}\p{N}]/u.test(w))
  if (alnum.length) words = alnum
  if (!words.length) return '?'
  const first = words[0][0]
  const last = words.length > 1 ? words[words.length - 1][0] : ''
  return (first + last).toUpperCase()
}

export function SharedWithChip({
  shares,
  max = SHARE_AVATARS,
  className,
}: {
  shares?: TaskShare[] | null
  max?: number
  className?: string
}) {
  const list = (shares || []).filter(s => s && s.email)
  if (list.length === 0) return null
  const shown = list.slice(0, max)
  const more = list.length - shown.length
  const phoneMore = list.length - Math.min(shown.length, PHONE_AVATARS)
  // Stable colour per person, but never the same as the avatar it overlaps.
  const colours: number[] = []
  for (const s of shown) {
    let c = hash(s.email.toLowerCase()) % BG.length
    if (colours.length && c === colours[colours.length - 1]) c = (c + 1) % BG.length
    colours.push(c)
  }
  const label = `Shared with ${list.length} ${list.length === 1 ? 'person' : 'people'}: ${list
    .map(s => (s.name ? `${s.name} <${s.email}>` : s.email))
    .join(', ')}`
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      data-shared-chip
      className={clsx(
        'inline-flex shrink-0 items-center gap-0.5 normal-case tracking-normal',
        className,
      )}
    >
      <UsersThree size={11} weight="duotone" aria-hidden="true" />
      <span className="inline-flex items-center -space-x-[3px]" aria-hidden="true">
        {shown.map((s, i) => (
          <span
            key={s.email}
            data-share-avatar
            style={{ zIndex: shown.length - i + 1 }}
            className={clsx(
              'relative h-[18px] w-[18px] shrink-0 items-center justify-center rounded-full',
              // Phone: two avatars, so the meta row keeps the tool logos on
              // its second line (the third returns from sm up).
              i >= PHONE_AVATARS ? 'hidden sm:inline-flex' : 'inline-flex',
              'text-[8px] font-semibold leading-none tracking-tight ring-[1.5px] ring-canvas',
              BG[colours[i]],
            )}
          >
            {s.initials || shareInitials(s.email, s.name)}
          </span>
        ))}
        {phoneMore > 0 && (
          <span data-share-more-phone className={clsx(MORE, 'inline-flex sm:hidden')}>+{phoneMore}</span>
        )}
        {more > 0 && (
          <span data-share-more className={clsx(MORE, 'hidden sm:inline-flex')}>+{more}</span>
        )}
      </span>
    </span>
  )
}

/** Shares for a row: the list endpoint's `shares`, else the thread header's
 *  bare `shared_with` emails (a search hit built from the detail payload). */
export function rowShares(t: { shares?: TaskShare[] | null; shared_with?: string[] | null }): TaskShare[] {
  if (t.shares && t.shares.length) return t.shares
  return (t.shared_with || []).filter(Boolean).map(email => ({ email }))
}
