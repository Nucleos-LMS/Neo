import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ArrowSquareOut, Copy, DownloadSimple, SquaresFour } from '@phosphor-icons/react'

import { attachmentDownloadHref, attachmentFileName } from '../lib/attachmentUrl'

import { useTabs } from '../lib/tabs'
import { classifyHref, type LinkTarget } from '../lib/linkTarget'
import { ownOrigins } from '../lib/ownOrigins'
import { readVisibleArea } from '../lib/visibleArea'
import { openExternal } from '../lib/openExternal'
import { openLinkInNewPaneTab, paneTabTarget } from '../lib/browserPane'

const APP_BASE = import.meta.env.BASE_URL.replace(/\/$/, '')
export const LONG_PRESS_MS = 500
/** Touch fires sooner: iOS's own long-press recognizer (text selection, link
 *  preview) also triggers at ~500ms and CANCELS the pointer when it wins, so
 *  an equal timer lost that race about two times in three (Avery:
 *  "not like randomly 30% of the time"). */
export const TOUCH_LONG_PRESS_MS = 380
const MOVE_SLOP = 8
/** A held thumb drifts more than a mouse. */
const TOUCH_SLOP = 12

/** The in-app href for a router path ("/tasks/12" -> "/app/tasks/12"), for
 *  `data-neo-href` on a tap target that navigates in code instead of being an
 *  <a> (task rows, "Prep thread", a notification). */
export function neoHref(path: string): string {
  return APP_BASE + (path.startsWith('/') ? path : '/' + path)
}

/** Attributes that make a non-<a> tap target behave like a link for the
 *  long-press / right-click menu. Spread them onto the element. */
export function neoLinkProps(path: string, label?: string): Record<string, string> {
  return label ? { 'data-neo-href': neoHref(path), 'data-neo-label': label } : { 'data-neo-href': neoHref(path) }
}

/** The element a press on `el` counts as a link press for, or null: a real
 *  <a href>, or any element carrying data-neo-href (a row or button that
 *  navigates in code). An ancestor with data-no-link-menu opts its subtree
 *  out (a control that owns its own long-press). */
export function linkFor(el: EventTarget | null): HTMLElement | null {
  if (!(el instanceof Element)) return null
  const a = el.closest('a[href], [data-neo-href]') as HTMLElement | null
  if (!a || a.closest('[data-no-link-menu]')) return null
  return a
}

/** The href of a link element: data-neo-href wins (it is the in-app route a
 *  coded tap target goes to), else the anchor's own href. */
export function hrefOf(a: Element): string | null {
  return a.getAttribute('data-neo-href') ?? a.getAttribute('href')
}

/** What the menu calls the link: an explicit data-neo-label, its text, else
 *  an image's alt, else the file/page name — never a bare 300-char signed
 *  URL. */
export function linkLabel(a: Element, href: string): string {
  const explicit = a.getAttribute('data-neo-label')?.trim()
  if (explicit) return explicit
  const text = (a.textContent || '').trim()
  if (text) return text
  const alt = a.querySelector('img')?.getAttribute('alt')?.trim()
  if (alt) return alt
  try {
    const u = new URL(href)
    const last = u.pathname.split('/').filter(Boolean).pop()
    return last ? decodeURIComponent(last) : u.host
  } catch {
    return href
  }
}

/** `pane`: an outside link pressed in a thread can open in a new tab of that
 *  thread's right-pane browser (decided when the menu opens). */
type MenuState = { x: number; y: number; target: LinkTarget; label: string; pane: boolean }

/**
 * Long-press (touch, pen OR a held mouse button) or RIGHT-CLICK on ANY link in
 * Neo opens a small menu: "Open in new Neo tab" for in-app pages and Neo files
 * (and, inside a thread, for other sites too: a NEW tab of the thread's
 * right-pane browser), "Open in browser" for other sites, "Download" for a task attachment (this
 * menu replaced the browser's own, so "Save link as" was gone), and "Copy link". One document-level listener
 * covers every link — message markdown, cards, Home, settings — so no
 * component has to opt in. Tap targets that navigate in code (task rows, Prep
 * thread, notifications) join by carrying data-neo-href (see neoLinkProps).
 *
 * A short tap or click is untouched. Right-click opens this menu too (Avery:
 * "on desktop, do a right click ... open a new tab option");
 * Shift+right-click still gets the browser's own menu.
 * The click that ends a long-press is swallowed so the link doesn't ALSO open.
 */
export default function LinkLongPress() {
  const { openInNewTab } = useTabs()
  const [menu, setMenu] = useState<MenuState | null>(null)
  const [copied, setCopied] = useState(false)
  const press = useRef<{
    x: number; y: number; a: HTMLElement; timer: number; touch: boolean
    /** iOS took this touch for a native gesture (touchcancel): no lift will
     *  ever be reported, so a scroll is what ends the press from here. */
    claimed?: boolean
  } | null>(null)
  const swallowClick = useRef(false)

  useEffect(() => {
    const cancel = () => {
      if (press.current) window.clearTimeout(press.current.timer)
      press.current = null
    }
    const onDown = (e: PointerEvent) => {
      const inFlight = press.current != null
      cancel()
      // A new press means the old press's click is never coming (iOS often
      // sends none after a long-press) — don't eat this one instead.
      swallowClick.current = false
      if (e.button !== 0) return
      // A second finger joining a press is a pinch, not a long-press (the
      // cancel above already ended the first finger's press). With NO
      // press in flight a non-primary touch still counts: WebKit marks a touch
      // non-primary while it believes an earlier one is still down, and a
      // touch it lost track of (the pane's frame, removed mid-gesture) would
      // otherwise disable the menu until a reload.
      if (!e.isPrimary && (inFlight || e.pointerType === 'mouse')) return
      const a = linkFor(e.target)
      if (!a) return
      const target = classifyHref(hrefOf(a), ownOrigins(), APP_BASE)
      if (!target) return
      const x = e.clientX
      const y = e.clientY
      const timer = window.setTimeout(() => {
        press.current = null
        swallowClick.current = true
        // Text a held press started selecting is noise, not intent.
        window.getSelection()?.removeAllRanges()
        try { navigator.vibrate?.(10) } catch { /* unsupported */ }
        const label = linkLabel(a, target.href)
        setCopied(false)
        setMenu({ x, y, target, label, pane: target.kind === 'external' && !!paneTabTarget(target.href) })
      }, e.pointerType === 'mouse' ? LONG_PRESS_MS : TOUCH_LONG_PRESS_MS)
      press.current = { x, y, a, timer, touch: e.pointerType !== 'mouse' }
    }
    const onMove = (e: PointerEvent) => {
      const p = press.current
      if (!p) return
      const slop = p.touch ? TOUCH_SLOP : MOVE_SLOP
      if (Math.abs(e.clientX - p.x) > slop || Math.abs(e.clientY - p.y) > slop) cancel()
    }
    // A TOUCH press is judged by touch events, not pointer events. iOS sends
    // pointercancel the instant any native gesture claims the touch (a 1px
    // pan, the text-selection recognizer), and the finger is still down and
    // still on the link — that cancel is what made the menu appear only some
    // of the time. Touch events keep flowing through all of that, so the
    // finger's own movement and lift decide.
    const onPointerCancel = (e: PointerEvent) => {
      if (press.current?.touch && e.pointerType !== 'mouse') return
      cancel()
    }
    // Judged on changedTouches, never touches[0] / touches.length: a touch
    // the browser still lists from an earlier gesture (one that ended on an
    // element that was then removed) sits first in `touches`, nowhere near
    // the link, and read as "moved" on the first jitter of the real finger;
    // and `touches` never emptied, so a lift could not end the press either.
    const onTouchMove = (e: TouchEvent) => {
      const p = press.current
      if (!p || !p.touch) return
      // (A synthetic event with no changedTouches falls back to touches.)
      for (const t of e.changedTouches.length ? e.changedTouches : e.touches) {
        if (Math.abs(t.clientX - p.x) > TOUCH_SLOP || Math.abs(t.clientY - p.y) > TOUCH_SLOP) { cancel(); return }
      }
    }
    const onTouchEnd = (e: TouchEvent) => {
      if (press.current?.touch && (e.changedTouches.length || e.touches.length === 0)) cancel()
    }
    // iOS sends touchcancel (not a lift) when one of its own gestures claims
    // the touch: the text loupe / selection recognizer, which stays armed
    // after the pane's typing field was focused ("after
    // I used the browser pane, long press on links stops working"). The
    // finger is still on the link, so the press stands, exactly as for
    // pointercancel; only a scroll that follows (the finger, now native) or
    // a new press ends it.
    const onTouchCancel = () => {
      if (press.current?.touch) press.current.claimed = true
    }
    // Capture phase on window runs before React's root listeners, so the
    // click that ends a long-press never reaches the link or its handlers.
    const onClick = (e: MouseEvent) => {
      if (!swallowClick.current) return
      swallowClick.current = false
      // Never eat a tap on the menu itself.
      if (e.target instanceof Element && e.target.closest('[data-testid="link-menu"]')) return
      e.preventDefault()
      e.stopPropagation()
    }
    // Android fires contextmenu on a touch long-press; that would put the
    // browser's menu on top of ours — suppress it. A MOUSE right-click (no
    // press in flight) opens our menu at the cursor; Shift+right-click is the
    // escape hatch to the browser's own menu (Inspect, Save link as…).
    const onContext = (e: MouseEvent) => {
      const a = linkFor(e.target)
      if (!a) return
      if (press.current?.touch || swallowClick.current) { e.preventDefault(); return }
      if (e.shiftKey) return
      const target = classifyHref(hrefOf(a), ownOrigins(), APP_BASE)
      if (!target) return
      e.preventDefault()
      cancel()
      setCopied(false)
      setMenu({
        x: e.clientX, y: e.clientY, target, label: linkLabel(a, target.href),
        pane: target.kind === 'external' && !!paneTabTarget(target.href),
      })
    }
    const onDragStart = (e: DragEvent) => { if (linkFor(e.target)) cancel() }
    // A scroll cancels a MOUSE press. A touch press is cancelled by the
    // finger moving (onTouchMove) — a scroll the finger didn't cause (the
    // thread streaming in a reply and pinning to the bottom) must not.
    const onScroll = () => { if (!press.current?.touch || press.current.claimed) cancel() }

    window.addEventListener('pointerdown', onDown, true)
    window.addEventListener('pointermove', onMove, true)
    window.addEventListener('pointerup', cancel, true)
    window.addEventListener('pointercancel', onPointerCancel, true)
    window.addEventListener('touchmove', onTouchMove, { capture: true, passive: true })
    window.addEventListener('touchend', onTouchEnd, true)
    window.addEventListener('touchcancel', onTouchCancel, true)
    window.addEventListener('click', onClick, true)
    window.addEventListener('contextmenu', onContext, true)
    window.addEventListener('dragstart', onDragStart, true)
    window.addEventListener('scroll', onScroll, true)
    return () => {
      cancel()
      window.removeEventListener('pointerdown', onDown, true)
      window.removeEventListener('pointermove', onMove, true)
      window.removeEventListener('pointerup', cancel, true)
      window.removeEventListener('pointercancel', onPointerCancel, true)
      window.removeEventListener('touchmove', onTouchMove, true)
      window.removeEventListener('touchend', onTouchEnd, true)
      window.removeEventListener('touchcancel', onTouchCancel, true)
      window.removeEventListener('click', onClick, true)
      window.removeEventListener('contextmenu', onContext, true)
      window.removeEventListener('dragstart', onDragStart, true)
      window.removeEventListener('scroll', onScroll, true)
    }
  }, [])

  // The swallow flag must not outlive the press it belongs to: a mouse
  // long-press released OFF the link produces no click, and the next real
  // click elsewhere would otherwise be eaten.
  useEffect(() => {
    if (!menu) return
    const t = window.setTimeout(() => { swallowClick.current = false }, 700)
    return () => window.clearTimeout(t)
  }, [menu])

  return menu ? (
    <LinkMenu
      menu={menu}
      copied={copied}
      onClose={() => setMenu(null)}
      onNeoTab={() => {
        setMenu(null)
        if (menu.target.kind !== 'external') openInNewTab(menu.target.path)
        // An outside link: a NEW tab of the thread's right-pane browser, the
        // way a plain tap opens it — never the tab Neo is driving.
        else openLinkInNewPaneTab(menu.target.href)
      }}
      onBrowser={() => {
        setMenu(null)
        openExternal(menu.target.href)
      }}
      onCopy={() => {
        void navigator.clipboard?.writeText(menu.target.href).then(
          () => { setCopied(true); window.setTimeout(() => setMenu(null), 600) },
          () => setMenu(null),
        )
      }}
    />
  ) : null
}

function LinkMenu({
  menu, copied, onClose, onNeoTab, onBrowser, onCopy,
}: {
  menu: MenuState
  copied: boolean
  onClose: () => void
  onNeoTab: () => void
  onBrowser: () => void
  onCopy: () => void
}) {
  const ref = useRef<HTMLDivElement>(null)
  const [pos, setPos] = useState<{ left: number; top: number } | null>(null)

  // Sit just below the finger, flipped above it near the bottom edge and
  // clamped inside the viewport either way.
  useLayoutEffect(() => {
    const el = ref.current
    if (!el) return
    const w = el.offsetWidth
    const h = el.offsetHeight
    const vw = window.innerWidth
    const vh = readVisibleArea().bottom
    const left = Math.max(8, Math.min(menu.x - w / 2, vw - w - 8))
    const below = menu.y + 14
    const top = below + h > vh - 8 ? Math.max(8, menu.y - h - 14) : below
    setPos({ left, top })
  }, [menu])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  const inNeo = menu.target.kind !== 'external'
  const dlHref = menu.target.kind === 'file' ? attachmentDownloadHref(menu.target.href) : null
  const download = dlHref ? { href: dlHref, name: attachmentFileName(menu.target.href) || 'download' } : null
  const item = 'flex w-full items-center gap-2.5 px-3 py-2.5 text-left text-[14px] text-ink hover:bg-bubble'
  return createPortal(
    <>
      <div className="fixed inset-0 z-[60]" onClick={onClose} aria-hidden="true" />
      <div
        ref={ref}
        role="menu"
        aria-label="Link options"
        data-testid="link-menu"
        data-no-link-menu=""
        style={pos ? { left: pos.left, top: pos.top } : { left: 0, top: 0, visibility: 'hidden' }}
        className="fixed z-[61] w-64 overflow-hidden rounded-xl border border-line bg-surface py-1 shadow-lift"
      >
        <p className="truncate px-3 pb-1 pt-1.5 text-2xs font-medium text-ink-muted" title={menu.target.href}>
          {menu.label}
        </p>
        {(inNeo || menu.pane) && (
          <button type="button" role="menuitem" onClick={onNeoTab} className={item}>
            <SquaresFour size={16} className="text-ink-soft" />
            Open in new Neo tab
          </button>
        )}
        <button type="button" role="menuitem" onClick={onBrowser} className={item}>
          <ArrowSquareOut size={16} className="text-ink-soft" />
          {inNeo ? 'Open in browser tab' : 'Open in browser'}
        </button>
        {download && (
          <a
            role="menuitem"
            href={download.href}
            download={download.name}
            onClick={() => window.setTimeout(onClose, 0)}
            data-testid="link-menu-download"
            className={item}
          >
            <DownloadSimple size={16} className="text-ink-soft" />
            Download
          </a>
        )}
        <button type="button" role="menuitem" onClick={onCopy} className={item}>
          <Copy size={16} className="text-ink-soft" />
          {copied ? 'Copied' : 'Copy link'}
        </button>
      </div>
    </>,
    document.body,
  )
}
