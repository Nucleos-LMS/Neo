import clsx from 'clsx'
import { omitProps } from './omit'

/* The secondary action that sits beside an <AccentButton> — outlined, no
 * fill. Its label is ink, so it has no contrast pairing to get wrong; it
 * is extracted for the same reason as the filled one, so that "Cancel"
 * next to "Send" is one decision rather than forty. */

export type GhostButtonSize = 'xs' | 'sm' | 'md'

const SIZE: Record<GhostButtonSize, string> = {
  xs: 'px-2.5 py-1 text-2xs',
  sm: 'px-3 py-1.5 text-2xs',
  md: 'px-4 py-1.5 text-[13px]',
}

type Common = {
  size?: GhostButtonSize
  uppercase?: boolean
  /** 'muted' for a tertiary control, 'danger' for a destructive one. Like
   *  AccentButton's accent, this is a prop rather than a className because
   *  two `hover:text-*` classes resolve by stylesheet order, not by the
   *  order the call site wrote them. */
  tone?: 'soft' | 'strong' | 'muted' | 'danger'
  className?: string
  children?: React.ReactNode
}

const TONE: Record<NonNullable<Common['tone']>, string> = {
  soft: 'text-ink-soft hover:text-ink',
  strong: 'text-ink',
  muted: 'text-ink-muted hover:text-ink',
  danger: 'text-ink-soft hover:text-red',
}

type AsButton = Common &
  Omit<React.ButtonHTMLAttributes<HTMLButtonElement>, 'className' | 'children'> & {
    href?: undefined
  }

type AsLink = Common &
  Omit<React.AnchorHTMLAttributes<HTMLAnchorElement>, 'className' | 'children'> & {
    href: string
  }

export type GhostButtonProps = AsButton | AsLink

function classes(
  size: GhostButtonSize,
  upper: boolean,
  tone: NonNullable<Common['tone']>,
  className?: string,
): string {
  return clsx(
    // No background on purpose: the outlined control in this tree sits on
    // whatever surface it was dropped on (card, canvas, bubble). Painting
    // bg-paper under it would be a visual change at every call site.
    'inline-flex items-center justify-center gap-1.5 rounded-pill border border-line',
    'font-medium transition-colors',
    'disabled:cursor-not-allowed disabled:opacity-50',
    SIZE[size],
    upper && 'uppercase tracking-wide',
    TONE[tone],
    className,
  )
}

const OWN = ['size', 'uppercase', 'tone', 'className', 'children'] as const

export function GhostButton(props: GhostButtonProps) {
  const { size = 'sm', uppercase = false, tone = 'soft', className, children } = props
  const cls = classes(size, uppercase, tone, className)
  const rest = omitProps(props, OWN)

  if (props.href !== undefined) {
    return (
      <a {...rest} href={props.href} className={cls}>
        {children}
      </a>
    )
  }

  return (
    <button type="button" {...rest} className={cls}>
      {children}
    </button>
  )
}
