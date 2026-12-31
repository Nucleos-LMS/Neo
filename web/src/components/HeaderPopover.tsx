import { useCallback, useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import clsx from 'clsx'
import { BLUR_DEFER_MS, placePanel, useVisibleArea } from '../lib/visibleArea'

/**
 * Anchoring + dismissal for a popover that hangs off a button in an app
 * header (the notification bell, the account menu).
 *
 * WHY THIS EXISTS: "clicking doesn't close it and it
 * doesn't register the closing click as only a closing click, I can do
 * background actions". Every page header is
 * `sticky top-0 z-10 … backdrop-blur`, and `backdrop-filter` makes that
 * header BOTH a stacking context AND the containing block for
 * `position: fixed` descendants. A popover rendered inside it therefore:
 *   1. gets a `fixed inset-0` click-catcher that covers only the HEADER
 *      STRIP instead of the viewport — so an outside click misses it
 *      entirely, lands on the page (the background action fires) and never
 *      dismisses the popover; and
 *   2. has its `z-50` clamped into the header's z-10 layer, so it paints
 *      UNDER the chat header (z-30), the composer (z-20) and the
 *      split-view panel.
 * Portalling to <body> escapes both. TaskHeader's menus already do this;
 * these two were the stragglers.
 */

export type PopoverAnchor = {
  /** Viewport y of the popover's top edge when it hangs BELOW the trigger. */
  top: number
  /** Viewport y of the trigger's own top edge — the anchor when it flips UP. */
  anchorTop: number
  left: number
  right: number
  wide: boolean
}

/** Below this much room, `placement="auto"` looks for more space above. */
const MIN_ROOM_BELOW = 240

/** Gap kept between the panel and the viewport edge. */
const EDGE_GUTTER = 12

/** Tailwind's `sm` breakpoint — below it the popover spans the viewport. */
const WIDE_PX = 640

/**
 * Measures the trigger button so the portalled surface can sit under it.
 * Re-measures on resize and on any scroll (headers are sticky, so the
 * button usually hasn't moved — the state bails when nothing changed
 * rather than re-rendering the open popover on every scroll frame).
 */
export function usePopoverAnchor(open: boolean) {
  const btnRef = useRef<HTMLButtonElement>(null)
  const [rect, setRect] = useState<PopoverAnchor | null>(null)

  const measure = useCallback(() => {
    const b = btnRef.current?.getBoundingClientRect()
    if (!b) return
    const next: PopoverAnchor = {
      top: Math.round(b.bottom + 8),
      anchorTop: Math.round(b.top),
      left: Math.round(b.left),
      right: Math.round(window.innerWidth - b.right),
      wide: window.innerWidth >= WIDE_PX,
    }
    setRect(r =>
      r &&
      r.top === next.top &&
      r.anchorTop === next.anchorTop &&
      r.left === next.left &&
      r.right === next.right &&
      r.wide === next.wide
        ? r
        : next,
    )
  }, [])

  useLayoutEffect(() => {
    if (!open) return
    measure()
    // The visual viewport moves (keyboard pan) WITHOUT a window scroll or
    // resize on iOS, and the trigger's rect moves with it.
    const vv = window.visualViewport
    window.addEventListener('resize', measure)
    window.addEventListener('scroll', measure, true)
    vv?.addEventListener('resize', measure)
    vv?.addEventListener('scroll', measure)
    return () => {
      window.removeEventListener('resize', measure)
      window.removeEventListener('scroll', measure, true)
      vv?.removeEventListener('resize', measure)
      vv?.removeEventListener('scroll', measure)
    }
  }, [open, measure])

  return { btnRef, rect }
}

/**
 * The surface itself: a full-viewport click-catcher plus the panel, both
 * portalled to <body>.
 *
 * The catcher is what makes a dismissing click mean ONLY "dismiss" — it is
 * the topmost element while the popover is open, so the click that closes
 * the popover never reaches the row, tab or composer underneath. It also
 * covers the trigger button, which is what turns a second press of the bell
 * into a close (the button itself never sees that click, so there is no
 * double toggle).
 */
export function HeaderPopover({
  open,
  rect,
  onClose,
  align = 'left',
  fill = true,
  placement = 'below',
  className,
  role,
  label,
  children,
}: {
  open: boolean
  rect: PopoverAnchor | null
  onClose: () => void
  /** Which edge of the trigger the panel lines up with on wide screens. */
  align?: 'left' | 'right'
  /** Span the viewport on phones (a feed). False keeps a narrow menu narrow. */
  fill?: boolean
  /**
   * `below` (default) always hangs the panel under the trigger — correct for
   * a header button, which always has the whole page beneath it.
   * `auto` is for a trigger that can sit anywhere down the page (a message
   * bubble): it flips the panel ABOVE the trigger when there is more room
   * there, and in both directions caps the height to the space that actually
   * exists so the panel can never be cut off by the viewport edge.
   */
  placement?: 'below' | 'auto'
  className?: string
  role?: string
  label?: string
  children: ReactNode
}) {
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [open, onClose])

  // Keep the panel ON SCREEN (iPad: the bell sits mid-header,
  // the 23rem panel hung off its left edge and ran past the right side of
  // the viewport, cutting every notification off). After layout, measure the
  // panel and pull it back inside the gutter on whichever side overflowed.
  const panelRef = useRef<HTMLDivElement>(null)
  const area = useVisibleArea(open)
  // The panel's rendered height, so a flipped-up panel can be placed by its
  // top edge and kept inside the visible area. Re-measured as content loads.
  const [panelH, setPanelH] = useState(0)
  const [fieldInside, setFieldInside] = useState(false)
  useLayoutEffect(() => {
    if (!open) { setPanelH(0); return }
    const el = panelRef.current
    if (!el) return
    const read = () => setPanelH(Math.round(el.getBoundingClientRect().height))
    read()
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(read) : null
    ro?.observe(el)
    return () => ro?.disconnect()
  }, [open, rect])
  useEffect(() => {
    if (!open) { setFieldInside(false); return }
    const check = () => setFieldInside(!!panelRef.current?.contains(document.activeElement))
    check()
    // focusout is deferred past the click (see BLUR_DEFER_MS in visibleArea).
    let t = 0
    const afterBlur = () => { window.clearTimeout(t); t = window.setTimeout(check, BLUR_DEFER_MS) }
    document.addEventListener('focusin', check)
    document.addEventListener('focusout', afterBlur)
    return () => {
      window.clearTimeout(t)
      document.removeEventListener('focusin', check)
      document.removeEventListener('focusout', afterBlur)
    }
  }, [open])
  const [nudge, setNudge] = useState<number | null>(null)
  useLayoutEffect(() => {
    if (!open || !rect) { setNudge(null); return }
    const el = panelRef.current
    if (!el) return
    const w = el.getBoundingClientRect().width
    const vw = window.innerWidth
    const want = align === 'right' ? vw - rect.right - w : rect.left
    const clamped = Math.max(EDGE_GUTTER, Math.min(want, vw - w - EDGE_GUTTER))
    setNudge(n => (clamped === want ? null : n === clamped ? n : clamped))
  }, [open, rect, align])

  if (!open || !rect) return null

  // Horizontal placement: stretch on phones, else hug an edge — clamped to
  // the viewport when hugging would push it off-screen.
  const horizontal: CSSProperties =
    !rect.wide && fill
      ? { left: EDGE_GUTTER, right: EDGE_GUTTER }
      : nudge != null
        ? { left: nudge }
        : align === 'right'
          ? { right: rect.right }
          : { left: rect.left }

  // Vertical placement, against the VISIBLE area (lib/visibleArea.ts), not
  // innerHeight: with the keyboard up a panel holding the focused field uses
  // the whole area above the keyboard and stays inside it even when its
  // trigger has scrolled away. Keyboard down + `below` is the old behaviour.
  const placed = placePanel({
    placement,
    below: rect.top,
    anchorTop: rect.anchorTop,
    area,
    panelH,
    gutter: EDGE_GUTTER,
    minRoomBelow: MIN_ROOM_BELOW,
    fieldInside,
  })
  const vertical: CSSProperties = { top: placed.top, maxHeight: placed.maxHeight }

  const style: CSSProperties = { ...horizontal, ...vertical }

  return createPortal(
    <>
      <div className="fixed inset-0 z-[99]" aria-hidden="true" onClick={onClose} />
      <div
        ref={panelRef}
        role={role}
        aria-label={label}
        style={style}
        className={clsx(
          'fixed z-[100] flex max-w-[calc(100vw-1.5rem)] flex-col overflow-hidden rounded-card',
          'border border-line bg-paper shadow-lift',
          className,
        )}
      >
        {children}
      </div>
    </>,
    document.body,
  )
}
