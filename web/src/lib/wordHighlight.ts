/**
 * The word cursor's DOM half (the arithmetic is lib/wordCursor).
 *
 * Finds the on-screen words of the paragraph being read and paints ONE of them.
 * It never touches the message's DOM: React owns those text nodes, and
 * splitting them into <span>s would make React's next update write into a
 * node that is no longer the whole text (or throw). So:
 *   - the CSS Custom Highlight API where it exists (Chrome/Edge 105+,
 *     Safari 17.2+, Firefox 140+): a Range is registered, the browser paints
 *     it, no element is added and nothing reflows;
 *   - elsewhere (older iOS Safari), a fixed-position overlay box drawn over the
 *     word's client rect, pointer-events none — likewise zero layout shift.
 */
import { blockForParagraph } from './readCursor'
import { autoScrollDelta, matchWords, nearestMapped, normWord } from './wordCursor'

/** Leaf text blocks of a message row, in reading order (same set the
 *  paragraph marker matches against). */
export function rowBlocks(row: Element): HTMLElement[] {
  return Array.from(row.querySelectorAll<HTMLElement>('p, li, h1, h2, h3, h4, h5, h6, blockquote, pre, td'))
    .filter(b => !b.querySelector('p, li'))
}

export type ScreenWord = { node: Text; start: number; end: number; norm: string }

/** Every word on screen in `blocks`, in order, with where its text lives. */
export function screenWords(blocks: HTMLElement[]): ScreenWord[] {
  const out: ScreenWord[] = []
  for (const b of blocks) {
    const walker = document.createTreeWalker(b, NodeFilter.SHOW_TEXT)
    let n: Node | null
    while ((n = walker.nextNode())) {
      const t = n as Text
      const re = /\S+/g
      let m: RegExpExecArray | null
      while ((m = re.exec(t.data))) {
        const norm = normWord(m[0])
        if (norm) out.push({ node: t, start: m.index, end: m.index + m[0].length, norm })
      }
    }
  }
  return out
}

/** The words of message `itemId` from the block showing `paraText` onward,
 *  mapped to `spoken` (normWord-folded spoken words). Null when the message or
 *  paragraph isn't on screen. */
export type WordMap = { block: HTMLElement; words: ScreenWord[]; map: number[] }
export function mapParagraph(itemId: string, paraText: string, spoken: string[]): WordMap | null {
  const row = document.querySelector(`[data-mid="${CSS.escape(itemId)}"]`)
  if (!row) return null
  const blocks = rowBlocks(row)
  const i = blockForParagraph(blocks.map(b => b.textContent || ''), paraText)
  if (i < 0) return null
  const words = screenWords(blocks.slice(i))
  return { block: blocks[i], words, map: matchWords(spoken, words.map(w => w.norm)) }
}

/** A Range over spoken word `idx` (or the nearest on-screen one). */
export function rangeFor(wm: WordMap, idx: number): Range | null {
  const j = nearestMapped(wm.map, idx)
  if (j < 0) return null
  const w = wm.words[j]
  if (!w.node.isConnected || w.end > w.node.data.length) return null
  const r = document.createRange()
  r.setStart(w.node, w.start)
  r.setEnd(w.node, w.end)
  return r
}

type HighlightRegistry = { set: (k: string, v: unknown) => void; delete: (k: string) => void }
function registry(): { reg: HighlightRegistry; Ctor: new (...r: Range[]) => unknown } | null {
  const reg = (globalThis.CSS as unknown as { highlights?: HighlightRegistry } | undefined)?.highlights
  const Ctor = (globalThis as unknown as { Highlight?: new (...r: Range[]) => unknown }).Highlight
  return reg && Ctor ? { reg, Ctor } : null
}

const overlays = new Map<string, { box: HTMLDivElement; range: Range }>()
let overlayListening = false
function placeOverlays() {
  for (const { box, range } of overlays.values()) {
    const r = typeof range.getBoundingClientRect === 'function' ? range.getBoundingClientRect() : null
    if (!r || !range.startContainer.isConnected || (!r.width && !r.height)) {
      box.style.display = 'none'
      continue
    }
    box.style.display = 'block'
    box.style.transform = `translate(${Math.round(r.left - 2)}px, ${Math.round(r.top - 1)}px)`
    box.style.width = `${Math.round(r.width + 4)}px`
    box.style.height = `${Math.round(r.height + 2)}px`
  }
}

/** Paint `range` as highlight `name` ('handsfree-word' = being read,
 *  'handsfree-word-paused' = where reading will resume). Null clears it. */
export function paintWord(name: string, range: Range | null): void {
  const hl = registry()
  if (hl) {
    if (range) hl.reg.set(name, new hl.Ctor(range))
    else hl.reg.delete(name)
    return
  }
  const cur = overlays.get(name)
  if (!range) {
    cur?.box.remove()
    overlays.delete(name)
    return
  }
  const box = cur?.box ?? document.createElement('div')
  if (!cur) {
    box.className = `${name}-overlay`
    box.setAttribute('aria-hidden', 'true')
    document.body.appendChild(box)
  }
  overlays.set(name, { box, range })
  if (!overlayListening) {
    overlayListening = true
    // Scrolling moves the word; the box follows (capture: any scroller).
    window.addEventListener('scroll', () => placeOverlays(), { capture: true, passive: true })
    window.addEventListener('resize', () => placeOverlays(), { passive: true })
  }
  placeOverlays()
}

/** The element that scrolls `el`: nearest ancestor with overflow-y
 *  auto/scroll that actually overflows, else the document. */
function scrollParent(el: Element): Element {
  for (let p = el.parentElement; p; p = p.parentElement) {
    const oy = getComputedStyle(p).overflowY
    if ((oy === 'auto' || oy === 'scroll') && p.scrollHeight > p.clientHeight) return p
  }
  return document.scrollingElement || document.documentElement
}

let lastAutoScrollAt = 0
/** Keep `target` (a word's range or a block) in view, unless the person
 *  scrolled recently (lib/wordCursor autoScrollDelta). */
export function keepInView(target: Range | Element, lastUserScrollAt: number): void {
  const now = performance.now()
  // A smooth scroll is still moving: don't stack another on it.
  if (now - lastAutoScrollAt < 700) return
  const el = target instanceof Range ? (target.startContainer.parentElement as Element | null) : target
  if (!el || typeof target.getBoundingClientRect !== 'function') return
  const r = target.getBoundingClientRect()
  const sp = scrollParent(el)
  const isDoc = sp === document.scrollingElement || sp === document.documentElement
  const vr = isDoc ? { top: 0, bottom: window.innerHeight } : sp.getBoundingClientRect()
  const delta = autoScrollDelta({
    wordTop: r.top, wordBottom: r.bottom, viewTop: vr.top, viewBottom: vr.bottom,
    now, lastUserScrollAt,
  })
  if (!delta) return
  lastAutoScrollAt = now
  const reduce = !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
  const opts = { top: delta, behavior: (reduce ? 'auto' : 'smooth') as ScrollBehavior }
  if (isDoc) window.scrollBy(opts)
  else (sp as HTMLElement).scrollBy?.(opts)
}
