import { useEffect, useState } from 'react'

/**
 * The phone/iPad keyboard vs the right-pane browser (P1b;
 * Avery: "The keyboard covers everything.
 * It doesn't scroll up high enough.").
 *
 * The pane's dock is position:fixed top..bottom against the LAYOUT viewport,
 * which a keyboard never shrinks, so the keyboard simply sat on top of the
 * streamed page. This reads the VISUAL viewport (what is actually visible
 * above the keyboard) so the dock can be sized to it, plus two facts the
 * pane acts on:
 *   - inDock: the focused field is inside the dock (address bar, vault
 *     search, or the hidden "type into the page" input);
 *   - typing: it is the hidden input, i.e. the person is typing INTO THE
 *     PAGE (only then does the vault panel fold away and Done / Next show).
 *
 * Works in Safari and the home-screen app alike: it does not depend on
 * lib/appViewport.ts (standalone only), but honours its keyboard flag.
 */
export const KEYBOARD_MIN = 120

export type PaneKb = {
  up: boolean
  top: number
  h: number
  typing: boolean
  inDock: boolean
}

const NOT_TEXT = ['button', 'checkbox', 'radio', 'submit', 'reset', 'file', 'range', 'color', 'image']

function editable(el: Element | null): boolean {
  if (!el) return false
  const h = el as HTMLElement
  if (h.isContentEditable) return true
  if (el.tagName === 'TEXTAREA') return true
  if (el.tagName !== 'INPUT') return false
  return !NOT_TEXT.includes(((el as HTMLInputElement).type || 'text').toLowerCase())
}

// Full height learned while nothing is focused: iOS can shrink innerHeight
// along with the visual viewport on the first keyboard of a launch.
let fullH = 0
// How many px of the screen the keyboard covered the last time it was up
// (0 = never seen this launch). A tap predicts the band from it.
let lastCover = 0

export function readPaneKeyboard(): PaneKb {
  const vv = window.visualViewport
  const inner = window.innerHeight
  const a = document.activeElement
  const ed = editable(a)
  if (!ed) fullH = Math.max(fullH, inner)
  const h = Math.round(vv ? vv.height : inner)
  const top = Math.round(vv ? Math.max(0, vv.offsetTop) : 0)
  const up =
    ed &&
    (document.documentElement.dataset.vpKeyboard === '1' || Math.max(inner, fullH) - h > KEYBOARD_MIN)
  if (up) lastCover = Math.max(0, Math.max(inner, fullH) - (top + h))
  return {
    up,
    top,
    h,
    typing: up && !!a?.hasAttribute('data-pane-kb'),
    inDock: up && !!a?.closest('[data-pane-dock]'),
  }
}

const same = (a: PaneKb, b: PaneKb) =>
  a.up === b.up && a.top === b.top && a.h === b.h && a.typing === b.typing && a.inDock === b.inDock

export function usePaneKeyboard(): PaneKb {
  const [kb, setKb] = useState<PaneKb>(() => readPaneKeyboard())
  useEffect(() => {
    const vv = window.visualViewport
    const timers: number[] = []
    const read = () => setKb(prev => {
      const next = readPaneKeyboard()
      return same(prev, next) ? prev : next
    })
    // iOS animates the keyboard over ~300-500ms and may not fire a final
    // resize; re-read a few times after anything that can move it.
    const settle = () => {
      read()
      for (const ms of [120, 350, 700]) timers.push(window.setTimeout(read, ms))
    }
    vv?.addEventListener('resize', settle)
    vv?.addEventListener('scroll', read)
    window.addEventListener('resize', settle)
    document.addEventListener('focusin', settle)
    document.addEventListener('focusout', settle)
    return () => {
      timers.forEach(t => window.clearTimeout(t))
      vv?.removeEventListener('resize', settle)
      vv?.removeEventListener('scroll', read)
      window.removeEventListener('resize', settle)
      document.removeEventListener('focusin', settle)
      document.removeEventListener('focusout', settle)
    }
  }, [])
  return kb
}

/** What fraction (0.15..1, top-anchored) of the streamed frame the person
 *  can actually see: the frame's rect clipped by the visible bottom (the
 *  keyboard's top edge, or the scroller's bottom, whichever is higher). The
 *  server lifts the focused field into the top third of that band. */
export function visibleFraction(img: { top: number; height: number }, visibleBottom: number): number {
  if (!img.height) return 1
  const f = (visibleBottom - img.top) / img.height
  return Math.min(1, Math.max(0.15, Math.round(f * 1000) / 1000))
}

/** A phone keyboard covers roughly this share of the screen (iPhone portrait
 *  with the suggestion strip: ~0.40). Used until a real one has been seen. */
export const DEFAULT_KEYBOARD_SHARE = 0.45

/** Where the visible area will END once the keyboard a tap is about to raise
 *  is up: the keyboard's top edge if it is already up, else the
 *  screen minus the cover last seen (or the default share). A tap sends the
 *  frame fraction above this with its "up", so the server can lift the field
 *  the moment it takes focus without waiting for the keyboard to be measured. */
export function predictedVisibleBottom(): number {
  const k = readPaneKeyboard()
  if (k.up) return k.top + k.h
  const full = Math.max(window.innerHeight, fullH)
  const cover = lastCover > KEYBOARD_MIN ? lastCover : Math.round(full * DEFAULT_KEYBOARD_SHARE)
  return Math.max(0, full - cover)
}
