import { useSyncExternalStore } from 'react'
import {
  Brain,
  RocketLaunch,
  Gear,
  Lightning,
  CheckCircle,
} from '@phosphor-icons/react'
import clsx from 'clsx'

/** Each frame carries its own vivid object color. */
const FRAMES = [
  { Icon: Brain,        color: 'text-purple' },
  { Icon: RocketLaunch, color: 'text-red'    },
  { Icon: Gear,         color: 'text-blue'   },
  { Icon: Lightning,    color: 'text-yellow' },
] as const

const INTERVAL_MS = 600

// The frame derives from WALL-CLOCK time, not a mount-time counter — so every
// StatusCycler everywhere shows the same frame at the same instant: within a
// page, across tabs, and across the split view's separate iframe realms
// (which can't share module state; a per-realm counter started whenever that
// pane mounted, so panes visibly drifted out of phase — jarring). The ticker
// polls faster than the frame length; useSyncExternalStore only re-renders
// when the derived frame actually changes. Runs only while a pending cycler
// is mounted.
const frameNow = () =>
  Math.floor(Date.now() / INTERVAL_MS) % FRAMES.length
const listeners = new Set<() => void>()
let ticker: number | null = null

function subscribe(cb: () => void): () => void {
  listeners.add(cb)
  if (ticker == null) {
    ticker = window.setInterval(() => {
      listeners.forEach(l => l())
    }, INTERVAL_MS / 4)
  }
  return () => {
    listeners.delete(cb)
    if (listeners.size === 0 && ticker != null) {
      window.clearInterval(ticker)
      ticker = null
    }
  }
}

const getSnapshot = frameNow

type Status = 'pending' | 'done' | 'idle'

/**
 * Neo's signature thinking-spinner — cycles brain → rocket → gear → lightning
 * (~600ms) while pending, lands on a green check when done. Every instance
 * shares one clock, so they stay perfectly in sync.
 */
export function StatusCycler({
  status,
  size = 14,
  className,
}: {
  status: Status
  size?: number
  className?: string
}) {
  if (status === 'done') {
    return (
      <CheckCircle
        size={size}
        weight="fill"
        className={clsx('text-green', className)}
        aria-label="Done"
      />
    )
  }
  if (status === 'idle') {
    return (
      <span
        className={clsx(
          'inline-block h-1.5 w-1.5 rounded-pill bg-ink-muted',
          className,
        )}
        aria-label="Idle"
      />
    )
  }
  return <PendingCycler size={size} className={className} />
}

/** Split out so only PENDING cyclers subscribe to the shared clock — done/idle
 *  ones render statically and don't keep the ticker alive. */
function PendingCycler({ size, className }: { size: number; className?: string }) {
  const frame = useSyncExternalStore(subscribe, getSnapshot, getSnapshot)
  const { Icon, color } = FRAMES[frame]
  return (
    <span
      role="status"
      aria-live="polite"
      aria-label="Neo is working"
      className={clsx('relative inline-flex', className)}
    >
      <Icon
        key={frame}
        size={size}
        weight="duotone"
        className={clsx(
          color,
          'animate-[statusPulse_var(--duration-slow)_var(--ease-humanist)]',
        )}
      />
    </span>
  )
}
