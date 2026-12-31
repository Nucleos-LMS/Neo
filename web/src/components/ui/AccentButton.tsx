import clsx from 'clsx'
import type { Accent } from './accents'
import { omitProps } from './omit'
import { ACCENT_FILL } from './accents'

/* The filled call-to-action.
 *
 * Before this existed there were ~51 hand-written copies of the same
 * Tailwind run across ~24 files, which is how one wrong label colour
 * became 51 wrong label colours. The fill and its label now come from
 * ACCENT_FILL as a pair, chosen by the `accent` prop.
 *
 * Note what does NOT make that safe: writing the pair last in the class
 * string. Tailwind resolves two competing classes by their order in the
 * emitted stylesheet, not by their order in the attribute, so a
 * `text-white` passed through `className` could win. The actual guarantee
 * is that no call site passes a label colour at all, which is a rule
 * rather than a mechanism — so it is asserted, in
 * neo/web/tests/test_home_a11y.py (every <AccentButton> is checked for a
 * raw text-white/text-paper) and in ui.a11y.test.tsx.
 *
 * No focus ring here on purpose: index.css ships a zero-specificity
 * `:where(...):focus-visible` for the whole app.
 */

export type AccentButtonSize = 'xs' | 'sm' | 'md' | 'lg'

/* Radius and weight are PROPS, not className overrides, because Tailwind
 * resolves `rounded-pill` vs `rounded-card` by stylesheet order rather than
 * by the order you wrote them — an override passed through className would
 * win or lose unpredictably. */
export type AccentButtonShape = 'pill' | 'card' | 'lg'

const SHAPE: Record<AccentButtonShape, string> = {
  pill: 'rounded-pill',
  card: 'rounded-card',
  lg: 'rounded-lg',
}

const SIZE: Record<AccentButtonSize, string> = {
  xs: 'px-2.5 py-1 text-2xs',
  sm: 'px-3 py-1.5 text-2xs',
  md: 'px-4 py-1.5 text-[13px]',
  lg: 'px-4 py-3 text-[15px]',
}

type Common = {
  accent?: Accent
  size?: AccentButtonSize
  /** Short all-caps label styling — the dominant card-action treatment. */
  uppercase?: boolean
  /** 'none' when the call site brings its own hover (a scale or an opacity
   *  fade); the default brightness bump would otherwise stack on top of it. */
  hover?: 'brightness' | 'none'
  shape?: AccentButtonShape
  weight?: 'medium' | 'semibold'
  className?: string
  children?: React.ReactNode
}

type AsButton = Common &
  Omit<React.ButtonHTMLAttributes<HTMLButtonElement>, 'className' | 'children'> & {
    href?: undefined
  }

type AsLink = Common &
  Omit<React.AnchorHTMLAttributes<HTMLAnchorElement>, 'className' | 'children'> & {
    href: string
  }

export type AccentButtonProps = AsButton | AsLink

function classes(
  accent: Accent,
  size: AccentButtonSize,
  upper: boolean,
  hover: 'brightness' | 'none',
  shape: AccentButtonShape,
  weight: 'medium' | 'semibold',
  className?: string,
): string {
  return clsx(
    'inline-flex items-center justify-center gap-1.5',
    SHAPE[shape],
    weight === 'medium' ? 'font-medium' : 'font-semibold',
    hover === 'brightness' && 'transition hover:brightness-110',
    'disabled:cursor-not-allowed disabled:opacity-50',
    SIZE[size],
    upper && 'uppercase tracking-wide',
    ACCENT_FILL[accent],
    className,
  )
}

const OWN = ['accent', 'size', 'uppercase', 'hover', 'shape', 'weight', 'className', 'children'] as const

export function AccentButton(props: AccentButtonProps) {
  const {
    accent = 'blue', size = 'sm', uppercase = false, hover = 'brightness',
    shape = 'pill', weight = 'semibold', className, children,
  } = props
  const cls = classes(accent, size, uppercase, hover, shape, weight, className)
  const rest = omitProps(props, OWN)

  if (props.href !== undefined) {
    return (
      <a {...rest} href={props.href} className={cls}>
        {children}
      </a>
    )
  }

  return (
    // `type` defaults to "button": a bare <button> inside a <form> submits it,
    // which is never what a card action wants.
    <button type="button" {...rest} className={cls}>
      {children}
    </button>
  )
}
