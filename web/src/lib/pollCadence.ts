/**
 * How often an open thread asks the server for new rows.
 *
 * FAST PICKUP (voice design, P2 / gap G2): a reply row sat unseen
 * for up to 3 s (avg 1.5 s) before hands-free could even start to speak it.
 * While a hands-free session is live the thread polls every 750 ms instead —
 * four tiny `messages?since=` requests a second for ONE user, bounded by the
 * hands-free lease (one talking copy of the app per account). Every other
 * open thread keeps the normal 3 s cadence.
 */

export const POLL_MS = 3000
export const HANDS_FREE_POLL_MS = 750
/** While a run is live the page re-syncs the tail (in-place edits the
 *  since-poll can't see) on a TIME cadence, so the faster hands-free poll
 *  doesn't multiply the heavier full-detail fetches. */
export const LIVE_RESYNC_MS = 15000

/** QUICK REACTIONS: right after a send, Neo may tap an emoji
 *  on your message within a second (neo/core/quick_react.py). A 3 s poll
 *  would make that "instant" ack arrive after you'd stopped looking, so the
 *  thread polls fast for a short burst after each send, then drops back. */
export const POST_SEND_BURST_POLL_MS = 400
export const POST_SEND_BURST_MS = 5000

export function pollIntervalMs(handsFree: boolean, burst = false): number {
  if (burst) return POST_SEND_BURST_POLL_MS
  return handsFree ? HANDS_FREE_POLL_MS : POLL_MS
}

export type Poller = {
  /** Re-read the cadence NOW: a pending wait is replaced by one of the
   *  current interval, so turning hands-free on doesn't sit out the rest of
   *  an old 3 s wait. A tick already in flight is left alone (it schedules
   *  the next one itself, at the current interval). */
  kick(): void
  /** The app came back to the foreground (or the network did): abandon a
   *  tick that is still "in flight" — iOS may have frozen it mid-request —
   *  and poll NOW (B). */
  wake(): void
  stop(): void
}

/** A tick still unsettled after this long is abandoned and the loop moves
 *  on (B: one hung request froze the thread until an app
 *  restart). Longer than any GET's own timeout, so this only fires when a
 *  request neither answered nor failed. */
export const TICK_STALL_MS = 30_000

/**
 * Run `tick` forever, one at a time, waiting `intervalMs()` between the end
 * of one tick and the start of the next. The interval is read fresh every
 * time, so flipping what it returns (hands-free on/off) takes effect at the
 * next schedule — or at once via `kick()`.
 */
export function startPoller(
  tick: () => Promise<void> | void,
  intervalMs: () => number,
  stallMs: number = TICK_STALL_MS,
): Poller {
  let stopped = false
  let inFlight = false
  let timer: ReturnType<typeof setTimeout> | undefined
  let stallTimer: ReturnType<typeof setTimeout> | undefined
  // Each run has a generation; an ABANDONED run that settles later must not
  // schedule a second loop next to the live one.
  let gen = 0

  const schedule = (ms = intervalMs()) => {
    if (stopped) return
    if (timer !== undefined) clearTimeout(timer)
    timer = setTimeout(run, ms)
  }
  const abandon = () => {
    gen++
    inFlight = false
    if (stallTimer !== undefined) clearTimeout(stallTimer)
    stallTimer = undefined
  }
  const run = async () => {
    timer = undefined
    if (stopped) return
    const mine = ++gen
    inFlight = true
    stallTimer = setTimeout(() => {
      if (mine !== gen || stopped) return
      abandon()
      schedule(0)
    }, stallMs)
    try {
      await tick()
    } catch {
      /* the tick owns its errors; a throw must never end the loop */
    } finally {
      if (mine === gen) {
        if (stallTimer !== undefined) clearTimeout(stallTimer)
        stallTimer = undefined
        inFlight = false
        schedule()
      }
    }
  }

  schedule()
  return {
    kick() {
      if (stopped || inFlight) return
      schedule()
    },
    wake() {
      if (stopped) return
      abandon()
      schedule(0)
    },
    stop() {
      stopped = true
      if (timer !== undefined) clearTimeout(timer)
      if (stallTimer !== undefined) clearTimeout(stallTimer)
      timer = undefined
      stallTimer = undefined
    },
  }
}
