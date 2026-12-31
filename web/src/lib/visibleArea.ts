import { useEffect, useLayoutEffect, useState, type RefObject } from 'react'
import { KEYBOARD_MIN, readPaneKeyboard } from './paneKeyboard'
import { safeAreaInsets } from './appViewport'

/**
 * ONE source for "the part of the screen a person can actually see".
 *
 * WHY (Avery: tap "Search emoji" in the reaction
 * picker on the iPhone app, the keyboard rises and the picker slides off the
 * TOP of the screen; "seems there's a general modal mismanagement problem").
 * Popups were each sizing themselves from `window.innerHeight` (the LAYOUT
 * viewport) and the trigger's rect. A keyboard never shrinks the layout
 * viewport on iOS: it shrinks and PANS the VISUAL viewport
 * (visualViewport.height / offsetTop). A popup pinned above a trigger that
 * had itself moved up therefore lost its top (the search box) off-screen.
 * This was first fixed for the Ask Neo sheet only (.task-panel-root); this
 * module is the shared form of the same fix.
 *
 * COORDINATES: every number here is in LAYOUT-viewport coordinates, i.e. the
 * same space as `getBoundingClientRect()` and as `position: fixed` offsets.
 * The visible area is therefore { top: vv.offsetTop, bottom: vv.offsetTop +
 * vv.height }. Safari tab and home-screen app alike; it does not depend on
 * lib/appViewport.ts (standalone only), which keeps owning #root. The two
 * agree because both read the same visualViewport.
 *
 * The keyboard flag reuses readPaneKeyboard() (focus in an editable AND the
 * visual viewport shrank by > KEYBOARD_MIN, or appViewport's flag), so the
 * "is a keyboard up" rule exists in exactly one place.
 */
export type VisibleArea = {
  /** Top of the visible area, layout-viewport y (visualViewport.offsetTop). */
  top: number
  /** Bottom of the visible area (above the keyboard when one is up). */
  bottom: number
  height: number
  /** Layout-viewport width (what fixed boxes span). */
  width: number
  /** An on-screen keyboard is up and an editable field has focus. */
  keyboard: boolean
}

export function readVisibleArea(): VisibleArea {
  const k = readPaneKeyboard()
  return {
    top: k.top,
    bottom: k.top + k.h,
    height: k.h,
    width: Math.round(window.innerWidth),
    keyboard: k.up,
  }
}

const same = (a: VisibleArea, b: VisibleArea) =>
  a.top === b.top && a.bottom === b.bottom && a.width === b.width && a.keyboard === b.keyboard

/**
 * Live visible area. Re-reads on visualViewport resize AND scroll (the pan),
 * window resize/orientation, and focus changes, plus a few follow-up reads
 * because iOS animates the keyboard over ~300-500ms and may not fire a final
 * event. `active=false` subscribes to nothing.
 */
/**
 * A tap outside a focused field blurs it BETWEEN its mousedown and its mouseup.
 * Re-rendering or re-measuring inside that window (a focusout handler that sets
 * state) made Chromium aim the mouseup at the element under the dismiss layer
 * and the click landed on <body>, so the first tap on a popover's click-catcher
 * did NOT dismiss it while a field was focused (found by e2e/realOrder.spec.ts;
 * fine on the pre-fix code). Blur reactions therefore run after the click has
 * been delivered. The keyboard going away still reports itself through the
 * visualViewport resize, so nothing waits on this.
 */
export const BLUR_DEFER_MS = 300
export function deferAfterBlur(timers: number[], fn: () => void): void {
  timers.push(window.setTimeout(fn, BLUR_DEFER_MS))
}

export function useVisibleArea(active = true): VisibleArea {
  const [area, setArea] = useState<VisibleArea>(() => readVisibleArea())
  useEffect(() => {
    if (!active) return
    const vv = window.visualViewport
    const timers: number[] = []
    const read = () => setArea(prev => {
      const next = readVisibleArea()
      return same(prev, next) ? prev : next
    })
    const settle = () => {
      read()
      for (const ms of [120, 350, 700]) timers.push(window.setTimeout(read, ms))
    }
    read()
    vv?.addEventListener('resize', settle)
    vv?.addEventListener('scroll', read)
    window.addEventListener('resize', settle)
    window.addEventListener('orientationchange', settle)
    document.addEventListener('focusin', settle)
    const afterBlur = () => deferAfterBlur(timers, read)
    document.addEventListener('focusout', afterBlur)
    return () => {
      timers.forEach(t => window.clearTimeout(t))
      vv?.removeEventListener('resize', settle)
      vv?.removeEventListener('scroll', read)
      window.removeEventListener('resize', settle)
      window.removeEventListener('orientationchange', settle)
      document.removeEventListener('focusin', settle)
      document.removeEventListener('focusout', afterBlur)
    }
  }, [active])
  return area
}

/**
 * Publishes --va-top / --va-h on <html> so a CSS-only surface can size itself
 * to the visible area (see `.va-fixed` in styles/index.css): a bottom sheet or
 * centred dialog stays above the keyboard with no per-component JS. Only
 * writes while a keyboard is up or when the values changed; with no keyboard
 * the vars are REMOVED so the CSS falls back to plain inset-0 / 100dvh, which
 * is exactly the old behaviour (nothing changes unless a keyboard is up).
 */
export function initVisibleArea(): void {
  if (typeof window === 'undefined' || typeof document === 'undefined') return
  const root = document.documentElement
  const vv = window.visualViewport
  let last = ''
  const timers: number[] = []
  const apply = () => {
    const a = readVisibleArea()
    const sig = a.keyboard ? `${a.top}|${a.height}` : ''
    if (sig === last) return
    last = sig
    if (a.keyboard) {
      root.style.setProperty('--va-top', `${a.top}px`)
      root.style.setProperty('--va-h', `${a.height}px`)
      root.dataset.vaKeyboard = '1'
    } else {
      root.style.removeProperty('--va-top')
      root.style.removeProperty('--va-h')
      delete root.dataset.vaKeyboard
    }
  }
  const settle = () => {
    apply()
    timers.splice(0).forEach(t => window.clearTimeout(t))
    for (const ms of [120, 350, 700]) timers.push(window.setTimeout(apply, ms))
  }
  vv?.addEventListener('resize', settle)
  vv?.addEventListener('scroll', apply)
  window.addEventListener('resize', settle)
  window.addEventListener('orientationchange', settle)
  document.addEventListener('focusin', settle)
  document.addEventListener('focusout', () => deferAfterBlur(timers, settle))
  apply()
}

/** A panel's vertical placement inside the visible area. Pure + tested. */
export type PlaceInput = {
  placement: 'below' | 'auto'
  /** Layout y of the panel's top when it hangs BELOW the trigger. */
  below: number
  /** Layout y of the trigger's top edge (the anchor when flipping UP). */
  anchorTop: number
  area: { top: number; bottom: number; keyboard: boolean }
  /** The panel's current rendered height (0 = not measured yet). */
  panelH: number
  gutter: number
  minRoomBelow: number
  /** The focused field lives inside this panel. */
  fieldInside: boolean
}
export type Placed = { top: number; maxHeight: number | undefined; flipUp: boolean }

export function placePanel(p: PlaceInput): Placed {
  const lo = p.area.top + p.gutter
  const hi = p.area.bottom - p.gutter
  const roomBelow = hi - p.below
  const roomAbove = p.anchorTop - 8 - lo
  // A keyboard with a field inside the panel: the panel may use the WHOLE
  // visible area (the field and some results must fit above the keyboard),
  // and is then shifted to sit inside it, wherever the trigger has gone.
  const grab = p.area.keyboard && p.fieldInside
  const flipUp = !grab && p.placement === 'auto' && roomBelow < p.minRoomBelow && roomAbove > roomBelow
  let maxHeight: number | undefined
  if (grab) maxHeight = Math.max(0, hi - lo)
  else if (p.placement === 'auto') maxHeight = Math.max(0, flipUp ? roomAbove : roomBelow)
  else if (p.area.keyboard) maxHeight = Math.max(0, roomBelow)
  // Short screens (landscape phone): a below-placed panel is never taller than
  // the visible area. Not conditional on its current height, which would make
  // the cap and the measured height chase each other.
  const overflowsBelow = !p.area.keyboard && p.placement === 'below'
  if (overflowsBelow) maxHeight = Math.max(0, hi - lo)
  // Whatever the placement, a panel is never taller than the visible area.
  if (maxHeight !== undefined) maxHeight = Math.min(maxHeight, Math.max(0, hi - lo))
  const h = Math.min(p.panelH || 0, maxHeight ?? Infinity)
  let top = flipUp ? p.anchorTop - 8 - h : p.below
  // Keep the whole panel on screen. A header menu below its trigger with no
  // keyboard keeps the old unclamped position.
  if (p.placement === 'auto' || p.area.keyboard || overflowsBelow) {
    top = Math.max(lo, Math.min(top, hi - h))
  }
  return { top: Math.round(top), maxHeight: maxHeight === undefined ? undefined : Math.round(maxHeight), flipUp }
}

/**
 * For a small portalled menu placed by its trigger (a link menu, a reply
 * menu): after layout, nudge it with the independent CSS `translate` so it is
 * wholly inside the visible area, wherever the trigger is and with or without
 * a keyboard. Uses `translate` (not `transform`/`top`) so it composes with a
 * menu that already positions itself with either. Re-runs as the visual
 * viewport moves.
 */
export function useKeepOnScreen(ref: RefObject<HTMLElement | null>, active: boolean, gutter = 8): void {
  useLayoutEffect(() => {
    if (!active) return
    const el = ref.current
    if (!el) return
    const fit = () => {
      el.style.translate = ''
      const r = el.getBoundingClientRect()
      const a = readVisibleArea()
      let dy = 0
      if (r.bottom > a.bottom - gutter) dy = a.bottom - gutter - r.bottom
      if (r.top + dy < a.top + gutter) dy = a.top + gutter - r.top
      let dx = 0
      if (r.right > a.width - gutter) dx = a.width - gutter - r.right
      if (r.left + dx < gutter) dx = gutter - r.left
      if (dx || dy) el.style.translate = `${Math.round(dx)}px ${Math.round(dy)}px`
    }
    fit()
    const vv = window.visualViewport
    vv?.addEventListener('resize', fit)
    vv?.addEventListener('scroll', fit)
    window.addEventListener('resize', fit)
    return () => {
      vv?.removeEventListener('resize', fit)
      vv?.removeEventListener('scroll', fit)
      window.removeEventListener('resize', fit)
    }
  })
}

// ---- Menus hanging under a header button (merged with the popup fix) ----
export type MenuAnchor = { top: number; right: number; maxHeight: number }
/** Gap kept between a menu and the edge of the usable screen. */
const MENU_MARGIN = 8
/** A menu is never squeezed below this; it moves up over its button instead. */
const MENU_MIN_HEIGHT = 160

/**
 * The y a menu must stop above: the bottom of the VISIBLE area while the
 * keyboard is up, else the iPhone home bar.
 *
 * "Keyboard up" must not wait for a focused field. The keyboard usually
 * arrives AFTER the tap that focused the field, but it can also arrive first
 * (a hardware-keyboard toggle, Android, a focus that lands a moment later):
 * the visual viewport has shrunk and a re-anchor ran, and nothing re-anchors
 * when focus then lands. Reading the shrink itself (like readPaneKeyboard
 * does) keeps the answer the same in either order. The merge of the 4373 model
 * picker with the popup fix had gated this on a focused editable and so lost
 * this (autopilot panel behind the keyboard in an ordinary browser tab,
 * e2e/headerMenus.spec.ts "field focused and keyboard up").
 */
export function usableBottom(): number {
  const vv = window.visualViewport
  const homeBar = window.innerHeight - safeAreaInsets().bottom
  if (!vv) return homeBar
  const shrunk = window.innerHeight - vv.height > KEYBOARD_MIN
  if (shrunk || readVisibleArea().keyboard || document.documentElement.dataset.vpKeyboard === '1') {
    return vv.offsetTop + vv.height
  }
  return homeBar
}

/**
 * Where a menu or panel hanging under `btn` goes, and how tall it may be before
 * it scrolls inside itself. Top, right and height are measured together: a cap
 * not tied to the button (`max-h-[70vh]`) cannot know how much room is left.
 * ONE rule for the model/mode menus and the autopilot form: start below the
 * part iOS panned off, end above the keyboard or home bar.
 */
export function menuAnchor(btn: HTMLElement): MenuAnchor {
  const b = btn.getBoundingClientRect()
  const floor = readVisibleArea().top + MENU_MARGIN
  const bottom = usableBottom() - MENU_MARGIN
  // Too little room under the button (short screen, keyboard up): pull the
  // menu up so it keeps a usable height, never past the top of the visible area.
  const top = Math.max(floor, Math.min(b.bottom + 4, bottom - MENU_MIN_HEIGHT))
  return { top, right: window.innerWidth - b.right, maxHeight: Math.max(MENU_MIN_HEIGHT, bottom - top) }
}
