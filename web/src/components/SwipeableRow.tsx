import { useRef, useState } from 'react'
import clsx from 'clsx'
import { eventTime } from '../lib/paintedOrder'
import { Archive, Trash } from '@phosphor-icons/react'

/**
 * A list row you can swipe horizontally (either direction) or long-press to
 * reveal its row actions. A plain tap calls `onOpen` (navigate); the revealed
 * buttons call `onArchive` / `onDelete`. Pointer events cover touch and mouse.
 *
 * Kept deliberately self-contained so the Tasks list can wrap each row without
 * pulling in a gesture library (the app is CSP-locked to self-hosted code).
 */
const ACTION_W = 76 // px — width of ONE revealed action

export function SwipeableRow({
  onOpen,
  onPress,
  onDelete,
  onArchive,
  children,
  className,
  linkProps,
}: {
  /** A plain tap. `downAt` is when the finger actually landed (the event's
   *  own timeStamp, performance.now() clock), not when the handler ran, so
   *  the list can tell which rows were on screen at that moment. */
  onOpen: (downAt?: number) => void
  /** The finger just landed (`landedAt`: the event's own timeStamp). Fired
   *  from pointerdown, while the DOM still holds the rows the touch was
   *  hit-tested against — the moment to decide WHICH thread the tap means.
   *  Deciding at lift-off instead used the row's position after any reorder
   *  that landed mid-press, i.e. the wrong position. */
  onPress?: (landedAt: number) => void
  onDelete: () => void
  /** Optional second action, revealed left of Delete. Archive stops the
   *  thread's work like Delete does, but keeps it forever instead of
   *  parking it in a bin that empties itself. */
  onArchive?: () => void
  children: React.ReactNode
  /** Extra classes on the clipping wrapper (e.g. a radius matching a glass row). */
  className?: string
  /** data-neo-href (+label) for the row (lib: neoLinkProps). When set, a
   *  long-press / right-click opens the link menu ("Open in new Neo tab")
   *  instead of revealing the actions — swipe still reveals them (Avery:
   *  "any hyperlink ... long press ... open a new tab"). */
  linkProps?: Record<string, string>
}) {
  const REVEAL = onArchive ? ACTION_W * 2 : ACTION_W
  const [dx, setDx] = useState(0)
  const [open, setOpen] = useState(false)
  const start = useRef<{ x: number; y: number; t: number; landed: number } | null>(null)
  const moved = useRef(false)
  const longTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  const clearLong = () => {
    if (longTimer.current) {
      clearTimeout(longTimer.current)
      longTimer.current = null
    }
  }

  const down = (x: number, y: number, landed: number, onLink: boolean) => {
    start.current = { x, y, t: Date.now(), landed }
    moved.current = false
    clearLong()
    // A long-press on a link row, or on a link inside the row, belongs to the
    // link menu (LinkLongPress), not the action reveal.
    if (linkProps || onLink) return
    longTimer.current = setTimeout(() => {
      setOpen(true)
      setDx(-REVEAL)
    }, 500)
  }

  const move = (x: number, y: number, e?: { preventDefault?: () => void }) => {
    if (!start.current) return
    const ddx = x - start.current.x
    const ddy = y - start.current.y
    if (Math.abs(ddx) > 8 || Math.abs(ddy) > 8) {
      moved.current = true
      clearLong()
    }
    if (Math.abs(ddx) > Math.abs(ddy) && Math.abs(ddx) > 8) {
      e?.preventDefault?.()
      const base = open ? -REVEAL : 0
      // Clamp: can swipe to reveal, or swipe back to close (never past edges).
      const next = Math.max(-REVEAL, Math.min(REVEAL, base + ddx))
      setDx(next)
    }
  }

  const up = () => {
    clearLong()
    const s = start.current
    start.current = null
    if (!s) return
    const wasTap = !moved.current && Date.now() - s.t < 400
    if (wasTap) {
      if (open) {
        setOpen(false)
        setDx(0)
      } else {
        onOpen(s.landed)
      }
      return
    }
    // Snap open if dragged past half the reveal width, else closed.
    if (dx <= -REVEAL / 2) {
      setOpen(true)
      setDx(-REVEAL)
    } else {
      setOpen(false)
      setDx(0)
    }
  }

  return (
    <div className={clsx('relative overflow-hidden', className)}>
      {/* Row actions sitting underneath the trailing edge. Delete is the
          outermost one so the muscle memory of a full swipe is unchanged. */}
      {onArchive && (
        <button
          type="button"
          aria-label="Archive thread"
          onClick={e => {
            e.stopPropagation()
            onArchive()
          }}
          className={clsx(
            'absolute inset-y-0 flex items-center justify-center bg-ink-soft text-white transition-opacity',
            open || dx < 0 ? 'opacity-100' : 'opacity-0',
          )}
          style={{ width: ACTION_W, right: ACTION_W }}
          tabIndex={open ? 0 : -1}
        >
          <Archive size={20} weight="bold" />
        </button>
      )}
      <button
        type="button"
        aria-label="Delete thread"
        onClick={e => {
          e.stopPropagation()
          onDelete()
        }}
        className={clsx(
          'absolute inset-y-0 right-0 flex items-center justify-center bg-red text-on-red transition-opacity',
          open || dx < 0 ? 'opacity-100' : 'opacity-0',
        )}
        style={{ width: ACTION_W }}
        tabIndex={open ? 0 : -1}
      >
        <Trash size={20} weight="bold" />
      </button>

      {/* The row itself, translated by the swipe. Pointer events cover mouse,
          touch, AND pen in a single code path — a plain mouse click on desktop
          is a tap (moved=false) and fires onOpen via up(). */}
      <div
        // Solid ONLY while swiped/open, when it must cover the actions it is
        // sliding off. At rest the actions are opacity-0 anyway, and a solid
        // row hid the page's colour glows behind an opaque slab.
        className={clsx('relative touch-pan-y', open || dx !== 0 ? 'bg-canvas' : 'bg-transparent')}
        style={{
          transform: `translateX(${dx}px)`,
          transition: start.current ? 'none' : 'transform 0.2s ease',
        }}
        {...linkProps}
        onPointerDown={e => {
          // Right / middle mouse button is not a tap: it must neither open
          // the row nor start a swipe (right-click opens the link menu).
          if (e.pointerType === 'mouse' && (e.button !== 0 || e.ctrlKey)) return
          try {
            e.currentTarget.setPointerCapture(e.pointerId)
          } catch {
            /* setPointerCapture unsupported — swipe still works, just no capture */
          }
          const landed = eventTime(e.timeStamp)
          onPress?.(landed)
          const onLink = e.target instanceof Element && !!e.target.closest('a[href], [data-neo-href]')
          down(e.clientX, e.clientY, landed, onLink)
        }}
        onPointerMove={e => move(e.clientX, e.clientY, e)}
        onPointerUp={up}
        onPointerCancel={up}
      >
        {children}
      </div>
    </div>
  )
}
