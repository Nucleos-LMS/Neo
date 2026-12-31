import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { Link, useMatch, useNavigate } from 'react-router-dom'
import { ArrowSquareOut, CaretRight, Globe, PushPin, X } from '@phosphor-icons/react'
import { DOCK_OPEN_EVENT, onPopIn, popOut } from '../../lib/cardDock'
import type { Msg, Pin, SecretMeta, DraftSendSnapshot } from '../../lib/api'
import { PANE_PIN_ID, sendDraft, discardDraft, confirmAction, dismissAction } from '../../lib/api'
import { Markdown } from '../Markdown'
import { fmtMsgTime } from '../../lib/live'
import { usePins } from '../../hooks/usePins'
import { DraftCardContainer } from './DraftCard'
import { ActionConfirmCard } from './ActionConfirmCard'
import { ConnectCard } from './ConnectCard'
import { SecretCard } from './SecretCard'
import { OtpCard } from './OtpCard'
import { BrowserRunCard } from './BrowserRunCard'
import { PinStateChip } from './CardStateChip'
import { ThreadCard } from './ThreadCard'
import { AppCard } from './AppCard'
import { BrowserPane } from './BrowserPane'
import { closeBrowserPane, onPanePopIn, openBrowserPane, popOutPane, useBrowserPane } from '../../lib/browserPane'
import { usePaneKeyboard } from '../../lib/paneKeyboard'
import { clampPaneWidth, readPaneWidth, widthFromPointer, writePaneWidth } from '../../lib/paneSize'
import type { HeaderExpandProps } from '../../lib/headerExpand'
import { WorkerDockColumn } from '../workers/WorkerDock'
import { releaseFocusWithin } from '../../lib/releaseFocus'
import { isOwnerMsg } from '../../lib/legacyNames'

/**
 * THE PIN DOCK (the owner: "pin cards I want to keep seeing...
 * right side collapsible dashboard so I don't need to keep scrolling up").
 *
 * PinDockFrame wraps the whole app body for LAYOUT, but pins are PER THREAD:
 * the dock and its collapsed tab render only while
 * a task thread is open, scoped to that thread's own pins — never on the
 * task list or any other page. When the dock is open on a desktop viewport
 * it reserves real column width, so the pages SHIFT left instead of being
 * covered (the standing panel rule: docked and non-modal on desktop, overlay
 * only on small screens). The panel itself is position:fixed below the tab
 * strip — the pages keep their own 100dvh scroll mechanics untouched.
 *
 * Every pinned card is the REAL card, bound to its home task: approving a
 * draft from the dock settles the one draft in that thread (the ThreadCard
 * rule — nothing is copied, a pin is a pointer the server re-resolves).
 */

const OPEN_KEY = 'echo:pin-dock-open'
const TOGGLE_EVENT = 'echo:pin-dock-toggle'

/**
 * The pin entry point that lives IN the thread header (the owner:
 * "position it in the header"). Renders only when THIS thread has pins —
 * with none there is nothing to open. Same 36px phone hit box as its header
 * neighbours; sm+ compacts with them.
 */
export function PinDockButton({
  taskNumber, expand, autoRun, onAutoRan,
}: { taskNumber: number } & HeaderExpandProps) {
  const { pins } = usePins()
  const count = pins.filter(p => Number(p.task) === Number(taskNumber)).length
  // Arrived from the task sheet (?open=pins): OPEN the dock (never
  // toggle — it may already be open from localStorage).
  useEffect(() => {
    if (autoRun !== 'pins') return
    window.dispatchEvent(new Event(DOCK_OPEN_EVENT))
    onAutoRan?.()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoRun])
  // The way back into an open browser pane is the header's own Browser
  // button now (BrowserHeaderButton). Now it is
  // ALWAYS in the header (idle globe = open a fresh browser), so the dock's
  // old browse-only globe stays retired: two globes in one row would be two
  // ways to do the same thing. This button is only ever about pins.
  if (count === 0) return null
  return (
    <button
      type="button"
      aria-label={`Pinned cards in this thread (${count})`}
      title="Pinned cards in this thread"
      data-expands={expand ? '' : undefined}
      onClick={() => (expand ? expand('pins') : window.dispatchEvent(new Event(TOGGLE_EVENT)))}
      className="relative flex h-9 w-9 shrink-0 items-center justify-center rounded-pill text-ink-muted transition-colors hover:bg-bubble hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue sm:h-6 sm:w-6"
    >
      <PushPin size={14} />
      <span className="absolute -right-0.5 -top-0.5 inline-flex h-4 min-w-4 items-center justify-center rounded-pill bg-blue px-1 text-[10px] font-semibold leading-none text-on-blue">
        {count}
      </span>
    </button>
  )
}

function readOpen(): boolean {
  try {
    return localStorage.getItem(OPEN_KEY) === '1'
  } catch {
    return false
  }
}

/** Below lg the dock OVERLAYS the page instead of docking beside it. */
const OVERLAY_QUERY = '(max-width: 1023.98px)'
function isOverlay(): boolean {
  try {
    return window.matchMedia(OVERLAY_QUERY).matches
  } catch {
    return false
  }
}

/** A horizontal swipe that starts inside something that scrolls sideways (a
 *  wide table, a code block) or inside an editor belongs to THAT element. */
function swipeBelongsToChild(target: EventTarget | null, root: HTMLElement): boolean {
  let el = target instanceof HTMLElement ? target : null
  // The live browser pane takes every gesture on its frame (it scrolls the
  // remote page); a swipe there must never close the dock.
  if (el?.closest('[data-no-dock-swipe]')) return true
  while (el && el !== root) {
    if (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName)) return true
    if (el.scrollWidth > el.clientWidth + 1) {
      const ox = getComputedStyle(el).overflowX
      if (ox === 'auto' || ox === 'scroll') return true
    }
    el = el.parentElement
  }
  return false
}

export function PinDockFrame({ children }: { children: React.ReactNode }) {
  const { pins: allPins, unpin, refresh } = usePins()
  const navigate = useNavigate()
  // Pins are PER THREAD (the owner: "pinning a card should be
  // per thread... it shouldn't show the pin ui on the task list"): the dock
  // and its collapsed tab exist only INSIDE a task thread, and show only the
  // cards pinned in THAT thread. Everywhere else — task list, home, settings
  // — no pin chrome renders at all.
  const threadMatch = useMatch('/tasks/:taskNumber')
  const threadNumber = Number(threadMatch?.params.taskNumber ?? NaN)
  const inThread = Number.isFinite(threadNumber) && threadNumber > 0
  const pins = inThread ? allPins.filter(p => Number(p.task) === threadNumber) : []
  const pane = useBrowserPane()
  const browsing = inThread && pane?.task === threadNumber
  const kb = usePaneKeyboard()
  // The pinned browser IS the pane while the pane is open — don't list it
  // twice; it comes back as a pin row the moment the pane closes.
  const listed = browsing ? pins.filter(p => p.card_id !== PANE_PIN_ID) : pins
  const fitKb = browsing && kb.up && kb.inDock
  // The dock SHOWS only when it has something in it (the owner:
  // "shouldn't a pane be closed by default for pinned stuff and
  // not like be uncloseable"). The remembered-open flag is global, so a dock
  // opened in one thread came up EMPTY in every other thread — where the
  // header pin button (count 0) doesn't render, leaving no way to close it.
  // The flag still remembers the preference; an empty thread just ignores it.
  const hasContent = browsing || pins.length > 0
  // Browser size (asked for by the owner): a dragged width (sm+)
  // and a full-screen mode. See lib/paneSize.
  const [paneW, setPaneW] = useState<number | null>(() => readPaneWidth())
  const [full, setFull] = useState(false)
  const [vw, setVw] = useState(() => (typeof window === 'undefined' ? 1440 : window.innerWidth))
  useEffect(() => {
    const onResize = () => setVw(window.innerWidth)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])
  useEffect(() => {
    if (!browsing) setFull(false)
  }, [browsing])
  useEffect(() => {
    if (!full) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setFull(false)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [full])
  const isFull = browsing && full
  // On a phone the browser IS the screen: the dock is
  // full width, so it must be an OPAQUE top layer and the thread beneath it
  // must be unreachable. A translucent glass dock let the thread's Connect
  // card and composer show through, and iOS kept handing focus (and its form
  // accessory bar) to the thread's composer, so the keyboard flickered.
  // `cover` itself is computed below, once `open` is known: it must only hold
  // while the dock is actually ON SCREEN.
  // The dragged width applies at sm+ only (a phone's dock is already full width).
  const dragW = browsing && !isFull && paneW != null && vw >= 640 ? clampPaneWidth(paneW, vw, isOverlay()) : null
  const resizeRef = useRef<{ id: number } | null>(null)
  const onResizeDown = (e: React.PointerEvent<HTMLDivElement>) => {
    e.preventDefault()
    e.stopPropagation()
    resizeRef.current = { id: e.pointerId }
    try {
      e.currentTarget.setPointerCapture(e.pointerId)
    } catch {
      /* capture unsupported: moves still arrive while over the handle */
    }
  }
  const onResizeMove = (e: React.PointerEvent<HTMLDivElement>) => {
    if (resizeRef.current?.id !== e.pointerId) return
    setPaneW(widthFromPointer(e.clientX, window.innerWidth, isOverlay()))
  }
  const onResizeUp = (e: React.PointerEvent<HTMLDivElement>) => {
    if (resizeRef.current?.id !== e.pointerId) return
    resizeRef.current = null
    setPaneW(w => {
      writePaneWidth(w)
      return w
    })
  }
  // A full-screen overlay never RE-opens itself on load: on a phone a
  // remembered "open" meant launching the app straight into the dock
  // (the owner, iOS — it came up open with nothing pinned).
  const [open, setOpen] = useState(() => readOpen() && !isOverlay())
  // Cover (opaque dock + INERT thread) only while the dock is SHOWN (
  // IMG recording of an earlier task on iOS): closing the dock keeps the pane
  // session (closeDock never clears it), so `browsing` stayed true and the
  // whole thread stayed `inert` with no dock on screen. An inert subtree takes
  // no touches, so a drag in the thread could not scroll it, landed on this
  // frame instead, and the app-wide pull-to-refresh read it as a pull from the
  // top (its spinner flickered). Same condition the dock itself renders on.
  const cover = open && hasContent && browsing && (vw < 640 || fitKb || isFull)
  // Whether opening pushed a history entry that a Back gesture should pop.
  const pushedRef = useRef(false)

  useEffect(() => {
    try {
      localStorage.setItem(OPEN_KEY, open ? '1' : '0')
    } catch {
      /* private mode — the dock just won't remember */
    }
  }, [open])

  // On overlay viewports the dock is a screen, so Back closes it: opening
  // pushes a same-URL history entry (the router state is copied, so React
  // Router sees no navigation) and the browser's back swipe / Android back
  // button pops it. Before this, iOS's edge back-swipe did nothing to the dock.
  const openDock = useCallback(() => {
    if (isOverlay() && !pushedRef.current) {
      try {
        window.history.pushState({ ...(window.history.state ?? {}), echoPinDock: true }, '')
        pushedRef.current = true
      } catch {
        /* no history API — the in-dock controls still close it */
      }
    }
    setOpen(true)
  }, [])

  const closeDock = useCallback(() => {
    if (pushedRef.current) {
      pushedRef.current = false
      window.history.back() // the popstate below is a no-op now; close directly
    }
    setOpen(false)
  }, [])

  // The ONLY entry point is the pin button in the thread header (the owner:
  // "position it in the header" — the floating edge tab sat over
  // list rows and implied a global dock). The header lives in another
  // component tree, so the button talks to the frame over a window event.
  useEffect(() => {
    const onToggle = () => (open ? closeDock() : openDock())
    window.addEventListener(TOGGLE_EVENT, onToggle)
    return () => window.removeEventListener(TOGGLE_EVENT, onToggle)
  }, [open, openDock, closeDock])

  // "Open in tray" on a card (and the pop-back-in below) only ever OPENS.
  useEffect(() => {
    const onOpen = () => {
      if (!open) openDock()
    }
    window.addEventListener(DOCK_OPEN_EVENT, onOpen)
    return () => window.removeEventListener(DOCK_OPEN_EVENT, onOpen)
  }, [open, openDock])

  // A popped-out card window popped back in: it already re-pinned the card
  // (server order puts it at the TOP), so refresh and open the tray — in the
  // window that is showing that card's thread.
  useEffect(
    () =>
      onPopIn(m => {
        void refresh().then(() => {
          if (Number(m.task) === threadNumber && !open) openDock()
        })
      }),
    [refresh, threadNumber, open, openDock],
  )

  // A popped-out browser docked back ("Dock to side"): reopen the SAME
  // session here, in the window showing that thread.
  useEffect(() => onPanePopIn(), [])

  useEffect(() => {
    const onPop = () => {
      if (pushedRef.current) {
        pushedRef.current = false
        setOpen(false)
      }
    }
    window.addEventListener('popstate', onPop)
    return () => window.removeEventListener('popstate', onPop)
  }, [])

  // Following a task link out of the overlay REPLACES the dock's history
  // entry, so Back from that task returns to the page under the dock instead
  // of landing on a dead same-URL step.
  const followLink = useCallback(
    (e: React.MouseEvent, to: string) => {
      if (!pushedRef.current || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return
      e.preventDefault()
      pushedRef.current = false
      setOpen(false)
      navigate(to, { replace: true })
    },
    [navigate],
  )

  // Swipe right to dismiss (the panel enters from the right, so it leaves to
  // the right). The panel tracks the finger; past ~1/4 of its width, or a
  // quick flick, it closes — otherwise it springs back.
  const asideRef = useRef<HTMLElement>(null)
  const swipe = useRef<{ x: number; y: number; t: number; locked: 'x' | 'y' | null } | null>(null)
  const [dragX, setDragX] = useState(0)
  // Closing the dock removes whatever field had focus in it (the browser's
  // typing field, a pinned card's input) — blur it first, while it is still
  // in the page (lib/releaseFocus.ts).
  const dockShown = open && inThread && hasContent
  useLayoutEffect(() => {
    if (!dockShown) return
    const el = asideRef.current
    return () => releaseFocusWithin(el)
  }, [dockShown])

  const onTouchStart = (e: React.TouchEvent) => {
    if (e.touches.length !== 1 || !asideRef.current) return
    if (swipeBelongsToChild(e.target, asideRef.current)) return
    const t = e.touches[0]
    swipe.current = { x: t.clientX, y: t.clientY, t: Date.now(), locked: null }
  }
  const onTouchMove = (e: React.TouchEvent) => {
    const s = swipe.current
    if (!s) return
    const t = e.touches[0]
    const dx = t.clientX - s.x
    const dy = t.clientY - s.y
    if (!s.locked) {
      if (Math.abs(dx) < 8 && Math.abs(dy) < 8) return
      s.locked = Math.abs(dx) > Math.abs(dy) * 1.2 && dx > 0 ? 'x' : 'y'
    }
    if (s.locked === 'x') setDragX(Math.max(0, dx))
  }
  const onTouchEnd = () => {
    const s = swipe.current
    swipe.current = null
    if (!s || s.locked !== 'x') return
    const w = asideRef.current?.offsetWidth ?? 360
    const fast = dragX / Math.max(1, Date.now() - s.t) > 0.5 && dragX > 40
    setDragX(0)
    if (dragX > w / 4 || fast) closeDock()
  }

  return (
    // overflow-x-clip: whatever a page gets wrong, the APP never scrolls
    // sideways (oversized header hit boxes pushed every thread
    // page wider than an iPhone). clip, not hidden — no scroll container, so
    // sticky headers inside keep working.
    <div className="flex min-w-0 overflow-x-clip">
      {/* Inert ONLY while the dock is actually open over the thread. A closed
          dock with this thread's browser session still alive left the thread
          inert, so the composer could never be tapped again on iOS (the
          owner) -- and the session outlives leaving the thread. */}
      <div className="min-w-0 flex-1" inert={(cover && open) || undefined} data-pane-covered={cover && open ? '1' : undefined}>
        {children}
      </div>

      {/* Opaque backdrop under the phone pane: covers whatever the dock does
          not (iOS's floating URL pill area, an overscrolled page) so no part
          of the thread is ever visible or tappable around the browser. */}
      {open && inThread && cover && (
        <div
          aria-hidden
          data-pane-backdrop
          className={clsx('fixed inset-x-0 touch-none bg-canvas', isFull ? 'z-[49]' : 'z-[39]')}
          style={{ top: '-50vh', height: '200vh' }}
        />
      )}

      {/* The Workers panel's docked column: in flow, so the page
          shrinks beside it on desktop; it sits left of the dock's column. */}
      <WorkerDockColumn taskNumber={inThread ? threadNumber : null} vw={vw} />

      {/* Desktop: reserve the column so pages re-centre beside the dock. */}
      {open && inThread && hasContent && (
        <div
          aria-hidden
          className={clsx('hidden shrink-0 lg:block', browsing ? 'w-[min(44rem,50vw)]' : 'w-[23rem]')}
          style={dragW != null ? { width: dragW } : undefined}
        />
      )}

      {/* No floating edge tab anywhere — the PinDockButton in the thread
          header is the one way in (the owner: the mid-screen tab
          sat over list rows and read as a system-wide dock). */}

      {open && inThread && hasContent && (
        <aside
          ref={asideRef}
          data-pane-dock
          aria-label={browsing ? 'Browser and pinned cards' : 'Cards pinned in this thread'}
          onTouchStart={onTouchStart}
          onTouchMove={onTouchMove}
          onTouchEnd={onTouchEnd}
          onTouchCancel={() => {
            swipe.current = null
            setDragX(0)
          }}
          className={clsx(
            'fixed bottom-0 right-0 flex w-full touch-pan-y flex-col border-l border-line sm:shadow-soft',
            cover ? 'bg-canvas' : 'glass-bar',
            isFull ? 'z-50' : 'z-40',
            isFull
              ? 'sm:w-full lg:w-full'
              : browsing
                ? 'sm:w-[min(44rem,100vw)] lg:w-[min(44rem,50vw)]'
                : 'sm:w-[23rem]',
          )}
          style={{
            ...(dragW != null ? { width: dragW } : {}),
            // A keyboard up over a field in the dock: the layout viewport
            // never shrinks, so size the dock to the VISUAL viewport or the
            // keyboard sits over the pane (P1b).
            ...(fitKb
              ? {
                  top: `calc(${kb.top}px + var(--echo-tabbar-h, 0px) + var(--electron-titlebar, 0px))`,
                  bottom: 'auto',
                  height: `calc(${kb.h}px - var(--echo-tabbar-h, 0px) - var(--electron-titlebar, 0px))`,
                }
              : // position:fixed ignores body padding, so on the Mac desktop
                // app the header (and its close chevron) sat UNDER the 34px
                // draggable title strip, which swallows clicks.
                { top: 'calc(var(--echo-tabbar-h, 0px) + var(--electron-titlebar, 0px))' }),
            transform: dragX ? `translateX(${dragX}px)` : undefined,
            transition: dragX ? 'none' : 'transform 160ms ease-out',
          }}
        >
          {browsing && !isFull && (
            // Drag the left edge to resize the browser (sm+). Double-click
            // returns to the default width.
            <div
              role="separator"
              aria-orientation="vertical"
              aria-label="Drag to resize the browser"
              title="Drag to resize, double-click to reset"
              data-no-dock-swipe
              data-testid="pane-resize"
              onPointerDown={onResizeDown}
              onPointerMove={onResizeMove}
              onPointerUp={onResizeUp}
              onPointerCancel={onResizeUp}
              onDoubleClick={() => {
                setPaneW(null)
                writePaneWidth(null)
              }}
              className="group absolute inset-y-0 -left-2 z-10 hidden w-4 cursor-col-resize touch-none sm:block"
            >
              <span className="absolute left-1/2 top-1/2 h-12 w-1.5 -translate-x-1/2 -translate-y-1/2 rounded-pill bg-ink-muted/50 group-hover:bg-blue group-active:bg-blue" />
            </div>
          )}
          {/* The header clears the iOS status bar / notch. The home-screen app
              runs black-translucent, so at top:0 this row sat UNDER the clock
              and the collapse chevron was untappable.
              When the tab strip is showing it already sits below the bar. */}
          <div
            className={clsx(
              'flex items-center gap-2 border-b border-line px-3 pb-2',
              // Typing into the page: every row above the frame costs page
              // height the keyboard already took — the pane's own
              // compact bar carries Done typing, so the dock header steps aside.
              browsing && kb.typing && 'hidden',
            )}
            style={{
              paddingTop:
                'max(0.5rem, calc(env(safe-area-inset-top, 0px) + 0.25rem - var(--echo-tabbar-h, 0px)))',
            }}
          >
            {browsing ? (
              <Globe size={15} className="shrink-0 text-ink-soft" />
            ) : (
              <PushPin size={15} className="shrink-0 text-ink-soft" />
            )}
            <span className="flex-1 text-xs font-medium uppercase tracking-wide text-ink">
              {browsing ? 'Browser' : 'Pinned in this thread'}
            </span>
            <button
              type="button"
              aria-label="Collapse the pin dock"
              onClick={closeDock}
              className="-mr-1 rounded-pill p-2 text-ink-soft hover:bg-bubble hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
            >
              <CaretRight size={18} />
            </button>
          </div>

          <div
            className={clsx(
              'min-h-0 flex-1 space-y-5 overscroll-contain px-3 pt-3',
              (kb.typing || isFull) && browsing ? 'flex flex-col overflow-hidden' : 'overflow-y-auto',
            )}
            style={{
              paddingBottom: kb.typing ? '0.5rem' : 'calc(0.75rem + env(safe-area-inset-bottom, 0px))',
            }}
          >
            {browsing && pane && (
              <BrowserPane
                key={pane.nonce}
                task={pane.task}
                url={pane.url}
                platform={pane.platform}
                runtime={pane.runtime}
                cs={pane.cs}
                takeover={pane.takeover}
                vm={pane.vm}
                tab={pane.tab}
                newTab={pane.newTab}
                expanded={isFull}
                onToggleExpand={() => setFull(f => !f)}
                onPopOut={u => {
                  if (popOutPane(u) && pins.length === 0) closeDock()
                }}
                onClose={() => {
                  closeBrowserPane()
                  if (pins.length === 0) closeDock()
                }}
              />
            )}
            {(kb.typing || isFull) && browsing ? null : listed.length === 0 ? (
              browsing ? null : <p className="px-1 py-6 text-center text-2xs text-ink-muted">
                Nothing pinned in this thread. Hover or tap any message or card
                and use its pin to keep it here. Swipe right or go back to close.
              </p>
            ) : (
              listed.map(p => (
                <PinEntry
                  key={`${p.task}:${p.card_id}`}
                  pin={p}
                  onUnpin={() => void unpin(p.task, p.card_id)}
                  onFollow={followLink}
                  reload={() => void refresh()}
                />
              ))
            )}
          </div>
        </aside>
      )}
    </div>
  )
}

function PinEntry({
  pin,
  onUnpin,
  onFollow,
  reload,
}: {
  pin: Pin
  onUnpin: () => void
  onFollow: (e: React.MouseEvent, to: string) => void
  reload: () => void
}) {
  if (pin.card_id === PANE_PIN_ID) return <PanePinEntry pin={pin} onUnpin={onUnpin} />
  return (
    <section aria-label={pin.title}>
      <div className="mb-1 flex items-center gap-1.5">
        <Link
          to={`/tasks/${pin.task}`}
          onClick={e => onFollow(e, `/tasks/${pin.task}`)}
          className="min-w-0 flex-1 truncate text-2xs font-medium text-ink-soft hover:text-ink hover:underline"
        >
          {pin.title}
        </Link>
        {/* Live / Finished HH:MM / Stopped — from the server, so a pinned
            card that ended long ago never reads as running. */}
        <PinStateChip pin={pin} />
        <span className="shrink-0 text-2xs text-ink-muted">#{pin.task}</span>
        {pin.available && (
          <button
            type="button"
            aria-label={`Pop out ${pin.title}`}
            title="Pop out into its own window"
            onClick={() => popOut(pin.task, pin.card_id)}
            className="shrink-0 rounded-pill p-0.5 text-ink-muted hover:bg-bubble hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
          >
            <ArrowSquareOut size={12} />
          </button>
        )}
        <button
          type="button"
          aria-label={`Unpin ${pin.title}`}
          title="Unpin"
          onClick={onUnpin}
          className="shrink-0 rounded-pill p-0.5 text-ink-muted hover:bg-bubble hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
        >
          <X size={12} />
        </button>
      </div>
      {pin.available && pin.message ? (
        // The thread cards carry their own page gutters (px-4 sm:px-8) and the
        // chat indent (article ml-12) — strip both inside the narrow dock, the
        // same recipe ThreadCard uses for its nested cards. .pin-card-solid
        // makes the card OPAQUE over the glass dock, with a faint glow
        // (Avery: mock A = lighter glass bg, solid cards).
        <div className="pin-card-solid [&_.px-4.sm\\:px-8]:px-0 [&_article]:ml-0 [&_article]:max-w-none">
          <PinCardBody pin={pin} reload={reload} />
        </div>
      ) : (
        <p className="rounded-card border border-line bg-bubble/40 px-3 py-2 text-2xs text-ink-muted">
          This card isn’t readable right now —{' '}
          <Link
            to={`/tasks/${pin.task}`}
            onClick={e => onFollow(e, `/tasks/${pin.task}`)}
            className="underline"
          >
            open the task
          </Link>
          .
        </p>
      )}
    </section>
  )
}

/** The thread's right-pane browser, pinned (Avery:
 *  after a reload or Back "it doesn't show that same interactive browser...
 *  It'd be nice if it pins itself automatically so you can click it to open
 *  that browser again"). Opening is a human tap, so it may take the live tab
 *  back from a window that died (takeover) — the same session, not a new one. */
function PanePinEntry({ pin, onUnpin }: { pin: Pin; onUnpin: () => void }) {
  const url = pin.pane?.url ?? ''
  let host = url
  try {
    host = new URL(url).host
  } catch {
    /* show the raw url */
  }
  return (
    <section aria-label="Pinned browser" className="rounded-card border border-line bg-paper px-3 py-2.5">
      <div className="flex items-center gap-2">
        <Globe size={16} className="shrink-0 text-ink-soft" />
        <div className="min-w-0 flex-1">
          <div className="text-xs font-medium text-ink">Browser</div>
          <div className="truncate text-2xs text-ink-muted" title={url}>
            {host || 'Unavailable'}
          </div>
        </div>
        {pin.available && url && (
          <button
            type="button"
            onClick={() =>
              openBrowserPane(pin.task, url, {
                ...(pin.pane?.platform ? { platform: pin.pane.platform } : {}),
                ...(pin.pane?.runtime ? { runtime: pin.pane.runtime } : {}),
                takeover: true,
              })
            }
            className="shrink-0 rounded-pill bg-blue px-3 py-1.5 text-2xs font-semibold text-on-blue hover:opacity-90 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
          >
            Open browser
          </button>
        )}
        <button
          type="button"
          aria-label="Unpin the browser"
          title="Unpin"
          onClick={onUnpin}
          className="shrink-0 rounded-pill p-1 text-ink-muted hover:bg-bubble hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
        >
          <X size={12} />
        </button>
      </div>
    </section>
  )
}

/** A pinned chat message: who said it, when, and the text itself. */
function PinnedMessage({ message: m }: { message: Msg }) {
  const who = isOwnerMsg(m) ? 'You' : m.author_name || (m.is_participant ? 'Teammate' : 'Neo')
  return (
    <div className="rounded-card border border-line bg-paper px-3 py-2.5 text-sm">
      <div className="mb-1 flex items-center gap-2 text-2xs text-ink-muted">
        <span className="font-medium text-ink-soft">{who}</span>
        {m.created_at ? <span className="tnum">{fmtMsgTime(m.created_at)}</span> : null}
      </div>
      <Markdown text={m.body ?? ''} />
    </div>
  )
}

/** The pinned message rendered as its REAL card — the same dispatch the
 *  thread uses, bound to the pin's home task so acting here settles there. */
function PinCardBody({ pin, reload }: { pin: Pin; reload: () => void }) {
  return <LiveActionCard task={pin.task} message={pin.message as Msg} reload={reload} />
}

/** A card row rendered as its REAL interactive card, bound to its home task —
 *  one dispatch, so acting on a pinned card settles the one card in its
 *  thread. (The "awaiting your action" strip that also used this is gone —
 *  the owner: no extra UI; re-emission moves the card instead.) */
export function LiveActionCard({
  task,
  message: m,
  reload,
}: {
  task: number
  message: Msg
  reload: () => void
}) {
  switch (m.kind) {
    case 'message':
      return <PinnedMessage message={m} />
    case 'draft': {
      const type = (m.draft_meta?.type ?? '').toString()
      if (type === 'browser') return <BrowserRunCard taskNumber={task} meta={m.draft_meta} />
      if (type === 'app') return <AppCard meta={m.draft_meta} />
      if (type === 'otp') return <OtpCard meta={m.draft_meta} />
      if (type === 'thread') {
        // hubTaskNumber only guards self-recursion; the dock is no task, so
        // -1 can never equal the target.
        return (
          <ThreadCard
            meta={m.draft_meta as unknown as Record<string, unknown>}
            hubTaskNumber={-1}
          />
        )
      }
      return (
        <DraftCardContainer
          taskNumber={task}
          rowId={typeof m.id === 'number' ? m.id : undefined}
          draftId={m.draft_id}
          meta={m.draft_meta}
          onSend={(snapshot?: DraftSendSnapshot) =>
            sendDraft(task, String(m.draft_id), snapshot).then(reload, e => { void reload(); throw e })
          }
          onDiscard={() => discardDraft(task, String(m.draft_id)).then(reload)}
        />
      )
    }
    case 'action_confirm':
      return (
        <ActionConfirmCard
          taskNumber={task}
          actionId={String(m.action_id)}
          body={m.body}
          confirmed={m.confirmed}
          dismissed={Boolean((m.draft_meta as { dismissed?: boolean } | undefined)?.dismissed)}
          onConfirm={() => confirmAction(task, String(m.action_id)).then(reload)}
          onDismiss={() => dismissAction(task, String(m.action_id)).then(reload)}
        />
      )
    case 'connect':
      return <ConnectCard meta={m.draft_meta} />
    case 'secret':
      return (
        <SecretCard
          taskNumber={task}
          meta={m.draft_meta as unknown as SecretMeta}
          confirmed={m.confirmed}
        />
      )
    default:
      return null
  }
}
