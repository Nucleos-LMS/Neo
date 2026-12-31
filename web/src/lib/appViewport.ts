/**
 * iOS home-screen app: fit the app to the area iOS actually lets the page
 * paint, and to the top of the keyboard while one is open.
 *
 * GAP (readout from an iPhone): screen 874, innerHeight 812,
 * visualViewport 812. That 62pt band at the bottom is WebKit bug 301994
 * (comment 12 reports the identical 874/812 on iOS 26.5): the system draws
 * it ABOVE the web layer, so no page box can paint into it. The round-5
 * "extend past innerHeight" idea cannot work and is gone. What we CAN do:
 * the home indicator lives inside that system band, so the page's own
 * env(safe-area-inset-bottom) padding (34pt) is pure dead space stacked on
 * top of the band. When the band is present (--app-sab: 0px) the composer
 * drops that padding and sits directly on the band. (See BAND MISFIRE
 * below: that 874/812 readout is also exactly an opaque status bar.)
 *
 * KEYBOARD (composer ~180pt above the keyboard): iOS keeps the
 * layout viewport full-height and PANS it (visualViewport.offsetTop) to show
 * the input. Shrinking the app to vv.height alone left that pan in place, so
 * the app sat 180pt too high. window.scrollTo can't undo it (the document
 * doesn't scroll; only the visual viewport moved), so #root is translated
 * DOWN by offsetTop (--app-vv-top) to cancel the pan exactly: header at the
 * top of the visible area, composer on the keyboard.
 *
 * Only runs in an iOS standalone app; everywhere else the vars stay unset
 * and the CSS falls back to 100dvh / env(), i.e. the old behaviour.
 *
 * BAND MISFIRE (iPhone 18 Pro "misaligned"). The band used to be
 * `screen.height - innerHeight >= 30`. But index.html dropped the
 * black-translucent status-bar meta, so every install made
 * since starts BELOW an opaque status bar, and that shortfall is the status
 * bar itself: 874 - 812 = 62 is exactly a Dynamic Island status bar, with no
 * bottom band at all. The old test therefore fired on EVERY such iPhone
 * (any model, any screen size) and zeroed the home-indicator padding, so
 * the composer sat on the home bar. It also zeroed ALL of it even when a
 * band was smaller than the inset. Now (bottomInsetPx, pure + tested):
 *   - the shortfall counts as a BOTTOM band only when the page provably
 *     starts at the top of the screen (env(safe-area-inset-top) > 0, i.e.
 *     it paints under a translucent status bar — an old install);
 *   - with an opaque status bar the shortfall can't be split between top
 *     and bottom, so WebKit's own env(safe-area-inset-bottom) is trusted;
 *   - a band only removes as much inset as it covers (max(0, sab - band)).
 * No screen size, model or status-bar height is assumed anywhere. The
 * numbers behind each decision are published (readViewport) and shown in
 * Settings -> General -> Screen readout, for a device we can't run here.
 */
const KEYBOARD_MIN = 120 // visual-viewport shrink that means a keyboard

export type BottomInsetInput = {
  /** Screen height in the current orientation (CSS px). */
  screenH: number
  /** Full layout-viewport height with the keyboard DOWN. */
  fullInner: number
  /** env(safe-area-inset-top), px. > 0 means the page starts at screen top. */
  sat: number
  /** env(safe-area-inset-bottom), px. */
  sab: number
}

/**
 * The bottom padding the composer should use, or null for "use
 * env(safe-area-inset-bottom) as is". Pure.
 */
export function bottomInsetPx(v: BottomInsetInput): number | null {
  if (!(v.sab > 0)) return null // nothing to correct
  // Opaque status bar: the page starts below it, so the shortfall is (at
  // least) the status bar. No basis to call any of it a bottom band.
  if (!(v.sat > 0)) return null
  const band = Math.round(v.screenH - v.fullInner)
  if (band < 1) return null // the page reaches the screen bottom
  return Math.max(0, Math.round(v.sab - band))
}

/**
 * SHELL HEIGHT (ScreenRecording_12-03-2026_10-53-26_1.mp4,
 * iPhone 18 Pro, 402x874pt): portrait, keyboard DOWN, the composer sat
 * two-thirds BELOW the bottom edge, at launch and again after rotating
 * landscape -> portrait. The shell was `max(innerHeight, fullH)`, and fullH
 * only ever grew: iOS fires `orientationchange` BEFORE innerHeight changes,
 * so the reset there re-learned the OLD orientation's height a frame later,
 * and a launch-time innerHeight taller than the settled one stuck the same
 * way. A shell taller than the visible area puts the bottom-docked composer
 * off screen. Now (nextShell, pure + tested):
 *   - the learned full height is keyed by viewport WIDTH, so a height
 *     learned in one orientation can never size the other;
 *   - with no field focused it follows innerHeight DOWN as well as up,
 *     except when the drop is keyboard-sized (> KEYBOARD_MIN): that is the
 *     known "keyboard gone, iOS slow to grow innerHeight back" lag
 *     (image_1_2_3.png), the one case the shell may stay taller;
 *   - it is never taller than the screen in the current orientation.
 */
export type ShellState = { fullByWidth: Record<number, number> }
export type ShellInput = {
  innerW: number
  innerH: number
  /** visualViewport.height (innerH where unsupported). */
  visible: number
  focused: boolean
  /** Screen height in the current orientation. */
  screenH: number
}
export type Shell = { state: ShellState; h: number; bodyH: number; keyboard: boolean; fullInner: number }

export function nextShell(prev: ShellState, v: ShellInput): Shell {
  const w = Math.round(v.innerW)
  const cap = v.screenH > 0 ? v.screenH : Infinity
  let full = Math.min(prev.fullByWidth[w] ?? 0, cap)
  // Unfocused: follow innerHeight both ways, except a keyboard-sized drop
  // (the iOS lag). Focused: keep what was learned (the keyboard is coming).
  if (!v.focused && !(full - v.innerH > KEYBOARD_MIN)) full = v.innerH
  const fullInner = Math.min(Math.max(v.innerH, full), cap)
  const keyboard = v.focused && fullInner - v.visible > KEYBOARD_MIN
  const h = Math.round(keyboard ? v.visible : fullInner)
  return {
    state: { fullByWidth: { ...prev.fullByWidth, [w]: full } },
    h,
    bodyH: Math.round(fullInner),
    keyboard,
    fullInner,
  }
}

/** The last measurement, for the on-device readout. */
export type ViewportReadout = {
  screenW: number
  screenH: number
  innerW: number
  innerH: number
  fullInner: number
  vvH: number | null
  vvTop: number | null
  sat: number
  sab: number
  dpr: number
  standalone: boolean
  keyboard: boolean
  appSab: string
}
let lastReadout: ViewportReadout | null = null
const readoutListeners = new Set<() => void>()
export function readViewport(): ViewportReadout | null {
  return lastReadout
}
export function subscribeViewport(fn: () => void): () => void {
  readoutListeners.add(fn)
  return () => { readoutListeners.delete(fn) }
}

let probe: HTMLDivElement | null = null
/** env(safe-area-inset-*) as numbers (0 where unsupported). */
export function safeAreaInsets(): { top: number; bottom: number } {
  if (typeof document === 'undefined' || !document.body) return { top: 0, bottom: 0 }
  if (!probe || !probe.isConnected) {
    probe = document.createElement('div')
    probe.setAttribute('aria-hidden', 'true')
    probe.style.cssText =
      'position:fixed;left:0;top:0;width:0;height:0;visibility:hidden;pointer-events:none;' +
      'padding-top:env(safe-area-inset-top);padding-bottom:env(safe-area-inset-bottom)'
    document.body.appendChild(probe)
  }
  const cs = getComputedStyle(probe)
  return { top: parseFloat(cs.paddingTop) || 0, bottom: parseFloat(cs.paddingBottom) || 0 }
}

/** A one-off measurement anywhere (Settings readout on a non-standalone
 *  page, where initAppViewport never ran). */
export function measureViewportNow(): ViewportReadout {
  const ins = safeAreaInsets()
  const vv = typeof window !== 'undefined' ? window.visualViewport : null
  return lastReadout ?? {
    screenW: window.screen.width,
    screenH: window.screen.height,
    innerW: window.innerWidth,
    innerH: window.innerHeight,
    fullInner: window.innerHeight,
    vvH: vv ? Math.round(vv.height) : null,
    vvTop: vv ? Math.round(vv.offsetTop) : null,
    sat: ins.top,
    sab: ins.bottom,
    dpr: window.devicePixelRatio || 1,
    standalone: false,
    keyboard: false,
    appSab: '(not set — not an iOS home-screen app)',
  }
}

function editableFocused(): boolean {
  const el = document.activeElement as HTMLElement | null
  if (!el) return false
  if (el.isContentEditable) return true
  const tag = el.tagName
  if (tag === 'TEXTAREA') return true
  if (tag !== 'INPUT') return false
  const type = (el as HTMLInputElement).type
  return !['button', 'checkbox', 'radio', 'submit', 'reset', 'file', 'range', 'color'].includes(type)
}

export function initAppViewport(): void {
  if (typeof window === 'undefined' || typeof document === 'undefined') return
  const ios = typeof CSS !== 'undefined' && CSS.supports('-webkit-touch-callout', 'none')
  const standalone =
    window.matchMedia?.('(display-mode: standalone)').matches ||
    (navigator as unknown as { standalone?: boolean }).standalone === true
  if (!ios || !standalone) return

  const root = document.documentElement
  const vv = window.visualViewport
  // Learned with the keyboard DOWN (with it up the shortfall says nothing).
  let sabPx: number | null = null
  // Full height learned while NO field is focused. A keyboard that has gone
  // away must put the app back to this, even if iOS is slow to grow
  // innerHeight / visualViewport back (image_1_2_3.png: keyboard gone, app
  // stuck at the keyboard-up height, bottom half empty).
  let shell: ShellState = { fullByWidth: {} }

  const screenH = () => {
    const portrait = window.matchMedia?.('(orientation: portrait)').matches ?? true
    const a = window.screen.height
    const b = window.screen.width
    return portrait ? Math.max(a, b) : Math.min(a, b)
  }

  const measure = () => {
    const inner = window.innerHeight
    const visible = vv ? vv.height : inner
    // Keyboard test compares against the FULL height, not today's
    // innerHeight (Avery, image_1_2_3_4_5_6.png): on the first
    // keyboard of a launch iOS can shrink innerHeight along with the visual
    // viewport, so `inner - visible` was ~0 and the keyboard went undetected.
    const next = nextShell(shell, {
      innerW: window.innerWidth,
      innerH: inner,
      visible,
      focused: editableFocused(),
      screenH: screenH(),
    })
    shell = next.state
    const { keyboard, h, fullInner } = next
    const ins = safeAreaInsets()
    if (!keyboard) sabPx = bottomInsetPx({ screenH: screenH(), fullInner, sat: ins.top, sab: ins.bottom })

    const top = keyboard && vv ? Math.max(0, Math.round(vv.offsetTop)) : 0
    root.style.setProperty('--app-vh', `${h}px`)
    // The shell is always the layout viewport (unchanged by the keyboard);
    // #root's offset lives INSIDE it, so the page never grows with the pan.
    root.style.setProperty('--app-body-h', `${next.bodyH}px`)
    root.style.setProperty('--app-vv-top', `${top}px`)
    // No bottom inset under a keyboard; with a proven system band, only the
    // part of the inset the band doesn't already cover (bottomInsetPx).
    const appSab = keyboard ? '0px' : sabPx != null ? `${sabPx}px` : ''
    if (appSab) root.style.setProperty('--app-sab', appSab)
    else root.style.removeProperty('--app-sab')
    root.dataset.vpKeyboard = keyboard ? '1' : '0'
    lastReadout = {
      screenW: window.screen.width,
      screenH: window.screen.height,
      innerW: window.innerWidth,
      innerH: inner,
      fullInner,
      vvH: vv ? Math.round(vv.height) : null,
      vvTop: vv ? Math.round(vv.offsetTop) : null,
      sat: ins.top,
      sab: ins.bottom,
      dpr: window.devicePixelRatio || 1,
      standalone: true,
      keyboard,
      appSab: appSab || 'env()',
    }
    readoutListeners.forEach(fn => fn())
    pinDockAncestors()
  }

  // SETTLE (Avery, image_1.png): the layout was right only after
  // a scroll. iOS animates the keyboard and its pan over ~300-500ms and does
  // not reliably fire a final visualViewport event when it stops, so a single
  // measure at focus time froze a mid-animation pan until the next scroll
  // event re-measured. Re-measure every frame for a while after anything
  // that can move the keyboard, until the numbers stop changing.
  let settleUntil = 0
  let settling = false
  let last = ''
  const tick = () => {
    measure()
    const sig = `${window.innerHeight}|${vv?.height}|${vv?.offsetTop}|${editableFocused()}`
    const now = performance.now()
    if (sig !== last) {
      last = sig
      settleUntil = Math.max(settleUntil, now + 300) // keep going while moving
    }
    if (now < settleUntil) requestAnimationFrame(tick)
    else settling = false
  }
  const settle = (ms = 900) => {
    settleUntil = Math.max(settleUntil, performance.now() + ms)
    if (!settling) {
      settling = true
      requestAnimationFrame(tick)
    }
  }

  // FIRST FOCUS LOSES THE HEADER (Avery, after r13: "the first
  // time you open to type it loses the top bar, the top bar fix takes in
  // subsequent loads"). To reveal a focused input, iOS scrolls the nearest
  // scrollable ANCESTORS of the field. The composer is no longer inside the
  // thread's scroller, so its ancestors are #root and the layout boxes
  // around the thread, none of which is ever meant to be scrolled: any
  // scrollTop there is iOS's reveal shift, and it pushes the sticky title
  // bar off the top. The first keyboard of a launch is the one WebKit reveals
  // against a guessed keyboard height before the viewport resizes, which is
  // why later opens looked fine. Pin those ancestors at 0, on every measure
  // and on every scroll they fire. The thread scroller is a sibling of the
  // dock, not an ancestor, so the conversation's own scrolling is untouched.
  const pinDockAncestors = () => {
    const dock = document.querySelector('[data-composer-dock]')
    for (let n = dock?.parentElement ?? null; n; n = n.parentElement) {
      if (n.scrollTop !== 0) n.scrollTop = 0
      if (n.scrollLeft !== 0) n.scrollLeft = 0
      if (n.id === 'root') break
    }
  }
  document.addEventListener(
    'scroll',
    e => {
      const dock = document.querySelector('[data-composer-dock]')
      const t = e.target
      if (dock && t instanceof Element && t !== dock && t.contains(dock)) pinDockAncestors()
    },
    { passive: true, capture: true },
  )

  measure()
  window.addEventListener('resize', () => settle())
  // No reset here: iOS fires this BEFORE innerHeight changes, so a reset
  // re-learned the old orientation's height. nextShell keys by width.
  window.addEventListener('orientationchange', () => settle(1200))
  vv?.addEventListener('resize', () => settle())
  vv?.addEventListener('scroll', () => settle())
  document.addEventListener('focusin', () => settle(1200))
  document.addEventListener('focusout', () => settle(1200))

  // NO drag-to-dismiss (r9 tried it; Avery: "scrolling down
  // fixes it"). A scroll is what recovers the layout, so a drag must never
  // blur the composer. Every finger lift re-measures instead.
  // Belt and braces: any finger lift re-measures, so a stale keyboard state
  // never survives the next touch.
  document.addEventListener('touchend', () => settle(600), { passive: true })

  lockPageDrag(root)
}

/**
 * PAGE DRAG LOCK (round 11, Avery: "Open up any task thread. Scroll
 * up, the content goes up, the input box also starts going up and moving up
 * the page once the page reaches the bottom of the scroll content, without
 * ever touching the input box or opening the keyboard").
 *
 * A drag that NO in-app scroller can absorb (an empty thread, or a thread
 * already at its end) falls through to iOS, which moves the PAGE itself:
 * the whole app, composer included, slides up and can stay there.
 * overscroll-behavior/overflow:hidden on html/body do not stop that in an
 * iOS home-screen app. So: at the first move of every drag, walk up from the
 * finger to #root; if some element there can still scroll in the drag's
 * direction, let the browser have it, otherwise cancel the drag. The page can
 * never be dragged; inner scrollers (thread, popovers, chip rows, a long
 * composer) scroll exactly as before. Pull-to-refresh is unaffected: its
 * listener on #root still sees every move (preventDefault does not stop
 * propagation).
 *
 * Only while the keyboard is DOWN: with it up, iOS's own pan is what reveals
 * the input, and that path is handled by the keyboard code above.
 * Plus a backstop: if the document does end up scrolled with no keyboard,
 * put it back to 0.
 */
export function lockPageDrag(html: HTMLElement): void {
  let x0 = 0
  let y0 = 0
  let decided = false
  let block = false

  const canScroll = (el: HTMLElement, dx: number, dy: number): boolean => {
    const cs = getComputedStyle(el)
    if (Math.abs(dy) >= Math.abs(dx)) {
      if (!/(auto|scroll)/.test(cs.overflowY) && el.tagName !== 'TEXTAREA') return false
      if (el.scrollHeight <= el.clientHeight + 1) return false
      // A scroller with contained overscroll (the thread) takes the drag even
      // at its end: it rubber-bands and springs back by itself without moving
      // the page (Avery, round 13: "you should be able to scroll the bottom
      // content up and have it bounce back"). Round 11 blocked that drag,
      // which killed the bounce. The composer is no longer inside the thread
      // scroller, so the bounce cannot carry it.
      if (/(contain|none)/.test(cs.overscrollBehaviorY || cs.overscrollBehavior)) return true
      // Finger moving UP (dy<0) scrolls content toward the end.
      return dy < 0
        ? el.scrollTop + el.clientHeight < el.scrollHeight - 1
        : el.scrollTop > 0
    }
    if (!/(auto|scroll)/.test(cs.overflowX)) return false
    if (el.scrollWidth <= el.clientWidth + 1) return false
    return dx < 0
      ? el.scrollLeft + el.clientWidth < el.scrollWidth - 1
      : el.scrollLeft > 0
  }

  document.addEventListener(
    'touchstart',
    e => {
      decided = false
      block = false
      if (e.touches.length !== 1) {
        decided = true // pinch etc.: leave alone
        return
      }
      x0 = e.touches[0].clientX
      y0 = e.touches[0].clientY
    },
    { passive: true, capture: true },
  )

  document.addEventListener(
    'touchmove',
    e => {
      if (html.dataset.vpKeyboard === '1') return
      if (!decided) {
        if (e.touches.length !== 1) {
          decided = true
          return
        }
        const dx = e.touches[0].clientX - x0
        const dy = e.touches[0].clientY - y0
        if (Math.abs(dx) < 2 && Math.abs(dy) < 2) return // not a drag yet
        decided = true
        block = true
        let n = e.target as HTMLElement | null
        while (n && n.nodeType === 1) {
          if (canScroll(n, dx, dy)) {
            block = false
            break
          }
          if (n.id === 'root') break
          n = n.parentElement
        }
      }
      if (block && e.cancelable) e.preventDefault()
    },
    { passive: false, capture: true },
  )

  // Backstop: no keyboard means the document has no business being scrolled.
  const unscroll = () => {
    if (html.dataset.vpKeyboard === '1') return
    if (window.scrollY !== 0 || window.scrollX !== 0) window.scrollTo(0, 0)
  }
  window.addEventListener('scroll', unscroll, { passive: true })
  document.addEventListener('touchend', () => setTimeout(unscroll, 50), { passive: true })
}
