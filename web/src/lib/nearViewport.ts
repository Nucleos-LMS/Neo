import { useEffect, useState, type RefObject } from 'react'

/** Unit tests run with an inert IntersectionObserver stub (src/test/setup.ts)
 *  that never fires; they set this flag so a card loads as it did before. */
function eager(): boolean {
  return !!(globalThis as { __NEO_EAGER_NEAR_VIEWPORT__?: boolean }).__NEO_EAGER_NEAR_VIEWPORT__
}

/** Nearest ancestor that scrolls vertically (the thread's message list), or
 *  null for the page itself. IntersectionObserver applies rootMargin to the
 *  ROOT only, so the margin must be set on the element that actually scrolls,
 *  or a card in a scrolled list would only load once fully on screen. */
function scrollParent(el: Element | null): Element | null {
  for (let p = el?.parentElement ?? null; p; p = p.parentElement) {
    const oy = getComputedStyle(p).overflowY
    if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay') && p.scrollHeight > p.clientHeight) return p
  }
  return null
}

/**
 * True once `ref`'s element has come within `marginPx` of being visible; it
 * never goes back to false (a card that has loaded keeps its data). Falls
 * back to true at once where IntersectionObserver is missing, so nothing is
 * ever left unloaded (a thread with 100 progress cards fetched all
 * 100 feeds on open, most of them hundreds of messages up).
 */
export function useNearViewport(ref: RefObject<Element | null>, marginPx = 600, enabled = true): boolean {
  const [near, setNear] = useState(false)
  useEffect(() => {
    if (near || !enabled) return
    const el = ref.current
    if (!el || typeof IntersectionObserver === 'undefined' || eager()) {
      setNear(true)
      return
    }
    const io = new IntersectionObserver(
      entries => {
        if (entries.some(e => e.isIntersecting)) {
          setNear(true)
          io.disconnect()
        }
      },
      { root: scrollParent(el), rootMargin: `${marginPx}px 0px` },
    )
    io.observe(el)
    return () => io.disconnect()
  }, [ref, marginPx, near, enabled])
  return near
}
