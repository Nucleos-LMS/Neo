import clsx from 'clsx'

/* An icon-only control.
 *
 * `label` is REQUIRED and becomes aria-label. An icon-only button with no
 * accessible name is announced as "button" and is the single most common
 * axe violation in a glyph-heavy UI; making the prop required means the
 * type checker catches it instead of the audit.
 */

export type IconButtonSize = 'sm' | 'md'

const SIZE: Record<IconButtonSize, string> = {
  sm: 'size-6',
  md: 'size-8',
}

export function IconButton({
  label,
  size = 'md',
  tone = 'muted',
  className,
  children,
  ...rest
}: {
  label: string
  size?: IconButtonSize
  tone?: 'muted' | 'ink' | 'danger'
  className?: string
  children?: React.ReactNode
} & Omit<React.ButtonHTMLAttributes<HTMLButtonElement>, 'className' | 'children' | 'aria-label'>) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      {...rest}
      className={clsx(
        'inline-flex shrink-0 items-center justify-center rounded-full transition-colors',
        'disabled:cursor-not-allowed disabled:opacity-50',
        SIZE[size],
        tone === 'danger'
          ? 'text-red-deep hover:bg-red-soft'
          : tone === 'ink'
            ? 'text-ink hover:bg-bubble'
            : 'text-ink-muted hover:bg-bubble hover:text-ink',
        className,
      )}
    >
      {children}
    </button>
  )
}
