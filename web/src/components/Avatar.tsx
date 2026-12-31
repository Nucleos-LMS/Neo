import clsx from 'clsx'
import type { Person, AvatarColor } from '../lib/people'
import { NeoIcon } from './NeoIcon'

type Size = 'xs' | 'sm' | 'md' | 'lg'

const SIZES: Record<Size, string> = {
  xs: 'h-5 w-5 text-[10px]',
  sm: 'h-7 w-7 text-xs',
  md: 'h-9 w-9 text-sm',
  lg: 'h-11 w-11 text-base',
}

const ICON_PX: Record<Size, number> = {
  xs: 18,
  sm: 24,
  md: 32,
  lg: 40,
}

const AVATAR_BG: Record<AvatarColor, string> = {
  red:    'bg-red',
  orange: 'bg-orange',
  yellow: 'bg-yellow',
  green:  'bg-green',
  blue:   'bg-blue',
  purple: 'bg-purple',
  pink:   'bg-pink',
  echo:   'bg-echo',
}

export function Avatar({
  person,
  size = 'md',
  className,
}: {
  person: Person
  size?: Size
  className?: string
}) {
  return (
    <span
      role="img"
      aria-label={person.name}
      className={clsx(
        'inline-flex shrink-0 items-center justify-center rounded-pill font-semibold text-white select-none',
        AVATAR_BG[person.color],
        SIZES[size],
        className,
      )}
    >
      {person.initials}
    </span>
  )
}

export function NeoAvatar({ size = 'md', className }: { size?: Size; className?: string }) {
  return (
    <span
      className={clsx(
        'inline-flex shrink-0 items-center justify-center select-none text-ink',
        SIZES[size],
        className,
      )}
    >
      <NeoIcon size={ICON_PX[size]} />
    </span>
  )
}
