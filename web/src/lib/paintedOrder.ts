import type { AppliedSwap } from './tapResolve'

/**
 * What the screen ACTUALLY shows, as opposed to what the DOM holds.
 *
 * The owner's bug (iPhone): come back to the list, it shows the
 * old order ABC, the new order BAC is already committed but not yet drawn,
 * you tap row 1 to open A and land in B. During a nav-back render the main
 * thread is busy; your touch is queued, and when it is finally dispatched the
 * browser hit-tests it against the NEW rows, which have never been on screen.
 * The old rule timed both sides with Date.now() taken while processing (the
 * swap when it was scheduled, the touch when its handler finally ran), so a
 * touch queued behind the redraw looked like it came after it.
 *
 * Fix: what you see is what you get. The swap's time is the first animation
 * frame AFTER the new rows hit the DOM (until then it is Infinity: not drawn,
 * nobody can have seen it), and the touch's time is the event's own
 * timeStamp (when the finger landed, not when JS got round to it). A tap that
 * landed before the new rows were drawn opens the row that was drawn there.
 */
export function createPaintTracker() {
  let painted: number[] = [] // rows as last drawn on screen
  let committed: number[] = [] // rows as last written to the DOM
  let swap: AppliedSwap | null = null
  const same = (a: number[], b: number[]) => a.length === b.length && a.every((n, i) => b[i] === n)
  return {
    /** The DOM now holds `order` (call from a layout effect, before paint). */
    commit(order: number[]) {
      if (same(order, committed)) return false
      committed = order.slice()
      // prev is what is ON SCREEN — if several commits land before a frame,
      // the screen still shows the last painted order, not the middle one.
      swap = { prev: painted.slice(), at: Infinity }
      return true
    },
    /** A frame that includes `order` started at `at` (rAF timestamp). */
    paint(order: number[], at: number) {
      if (!same(order, committed)) return // superseded by a later commit
      painted = order.slice()
      if (swap && swap.at === Infinity) swap.at = at
    },
    swap: () => swap,
  }
}

/** An event's timeStamp on the performance.now() clock. Every current browser
 *  already uses that clock; very old WebKit used epoch ms. */
export function eventTime(timeStamp: number, nowPerf = performance.now(), nowEpoch = Date.now()): number {
  if (!(timeStamp > 0)) return nowPerf
  return timeStamp > 1e12 ? nowPerf - (nowEpoch - timeStamp) : timeStamp
}
