import clsx from 'clsx'

import { assistantName } from '../lib/brand'
type Props = {
  size?: number
  className?: string
}

const ICON_URL = `${import.meta.env.BASE_URL}neo-icon.png`

/**
 * Assistant brand mark. The PNG lives in /public — the official asset
 * supplied by the owner, with the
 * white background dropped to transparency via PIL.
 */
export function NeoIcon({ size = 24, className }: Props) {
  return (
    <img
      src={ICON_URL}
      width={size}
      height={size}
      alt={assistantName()}
      className={clsx('inline-block select-none', className)}
      draggable={false}
    />
  )
}
