/**
 * Carry an audio unlock across a navigation.
 *
 * iOS only lets an <audio> element start playing inside a user gesture, and
 * the unlock is per-ELEMENT: an element first played inside a tap can be
 * re-sourced and replayed later, one that was not can never play at all.
 *
 * That is fine while hands-free is entered by tapping a button in the thread
 * it runs in — the tap and the session are in the same place. It breaks for
 * "call Neo" from the home screen, where the tap has to mint a thread (an
 * await) and navigate before the session can start, by which point the gesture
 * is long gone and Neo would be unable to speak until the user tapped again.
 *
 * So the tap claims an element immediately, SYNCHRONOUSLY, before any await,
 * and parks it here for the hands-free session that is about to start to pick
 * up. Expires quickly: a stale unlocked element held across unrelated
 * navigation is a silent surprise later, and re-claiming is free.
 */
let claimed: HTMLAudioElement | null = null
let claimedAt = 0

const MAX_AGE_MS = 30_000

/**
 * Call this FIRST in a click handler — before any `await` — to claim the
 * gesture for an element the next hands-free session will reuse.
 *
 * `silentSrc` must be a real same-origin clip (the CSP forbids data: audio).
 */
export function claimAudioGesture(silentSrc: string): void {
  try {
    const el = claimed ?? new Audio(silentSrc)
    el.src = silentSrc
    // The play() promise may reject (no gesture, autoplay policy); the element
    // is still claimed if it resolves, and nothing breaks if it doesn't.
    void el.play().catch(() => {})
    claimed = el
    claimedAt = Date.now()
  } catch {
    claimed = null
  }
}

/** Take the claimed element, if one was claimed recently. Single-use. */
export function takeAudioGesture(): HTMLAudioElement | null {
  const el = claimed
  const fresh = el && Date.now() - claimedAt < MAX_AGE_MS
  claimed = null
  claimedAt = 0
  return fresh ? el : null
}

/**
 * Park an element that is ALREADY unlocked (a hands-free session's own, as a
 * voice thread switch unmounts it — lib/voiceCarry) for the next session to
 * adopt through takeAudioGesture. No play() here: it played inside a gesture
 * long ago, which is the whole point.
 */
export function parkAudioGesture(el: HTMLAudioElement | null): void {
  if (!el) return
  claimed = el
  claimedAt = Date.now()
}
