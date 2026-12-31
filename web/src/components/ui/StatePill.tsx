import clsx from 'clsx'
import type { PillTone } from './accents'
import { PILL_TINT } from './accents'

/* A non-interactive status chip: "ACTIVE", "3 OVERDUE", "Needs approval".
 *
 * The tint/label pair comes from PILL_TINT, which uses the `-deep` label
 * tokens. The pattern this replaces (`bg-<fam>-soft text-<fam>`) failed AA
 * in the light theme on every family but purple — and because a pill is
 * usually 11px uppercase, it was failing at the size where contrast
 * matters most.
 *
 * It renders a <span>: a status is not a control. If something is
 * clickable, it is a button — use GhostButton or AccentButton.
 */

export type StatePillSize = 'sm' | 'md'

/* Padding and gap travel together: a call site that overrode `gap-1` with
 * `gap-1.5` through className would be relying on stylesheet order. */
const SIZE: Record<StatePillSize, string> = {
  sm: 'gap-1 px-2 py-0.5',
  md: 'gap-1.5 px-3 py-1.5',
}

export function StatePill({
  tone = 'neutral',
  size = 'sm',
  uppercase = true,
  className,
  children,
  ...rest
}: {
  tone?: PillTone
  size?: StatePillSize
  uppercase?: boolean
  className?: string
  children?: React.ReactNode
} & Omit<React.HTMLAttributes<HTMLSpanElement>, 'className' | 'children'>) {
  return (
    <span
      {...rest}
      className={clsx(
        'inline-flex items-center rounded-pill text-2xs font-medium',
        SIZE[size],
        uppercase && 'uppercase tracking-wide',
        PILL_TINT[tone],
        className,
      )}
    >
      {children}
    </span>
  )
}
