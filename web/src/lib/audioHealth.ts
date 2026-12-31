/**
 * AUDIO HEALTH for hands-free playback (Avery: "the audio keeps
 * dying after a number of interactions; it needs to be turned off and on
 * again").
 *
 * What the recorder showed:
 *  - ONE <audio> element plays everything: the unlock clip, every paragraph,
 *    the "sent" chime. A paragraph's `onended` stayed installed after it
 *    finished, so the chime's own 'ended' (or a late one from a reloaded
 *    element) fired it AGAIN — tts_ended for a key that had ended minutes
 *    earlier, which then called finishItem() → advance() and started reading
 *    in the middle of whatever else was going on.
 *  - After the mic is re-acquired (CarPlay / Bluetooth interruption → track
 *    muted → reacquire) the element itself goes bad: the plain-wav chime is
 *    refused with NotSupportedError, and Avery hears nothing while the word
 *    cursor (driven by currentTime) keeps moving.
 *  - play() pending for 74s / 375s — the page was frozen (no events at all in
 *    those gaps, not even the 50Hz gate's), so the watch must re-check the
 *    moment the page thaws.
 *
 * So every playing paragraph is WATCHED: a play() that does not resolve in
 * PLAY_PENDING_MS, a clock that stops moving for CLOCK_STUCK_MS, or an
 * 'ended' that arrives well short of the clip's duration is a fault. A fault
 * resets the element and retries the SAME paragraph once from the cursor;
 * a second fault parks the cursor and asks for a tap (see the provider's
 * healAudio). Pure: the provider samples the element and acts.
 *
 * Why not measure the OUTPUT level (createMediaElementSource + analyser) —
 * "currentTime moving does not prove sound"? Because on iOS that reroutes the
 * element THROUGH the AudioContext for good, and the context hands-free has is
 * the mic's: the recorder shows it 'suspended' / 'interrupted' after every
 * route change (ctx "asleep"). A suspended context MUTES a routed element, so
 * the probe would itself cause the silence it is meant to detect, in exactly
 * the moments that matter. The clock + fault + proactive-reset approach adds
 * no new way to go silent.
 */
import { SILENT_PLAY_MS, SILENT_PLAY_MIN_ADVANCE_SEC } from './silentPlay'

/** play() still pending after this long = the element is wedged. */
export const PLAY_PENDING_MS = 3_000
/** A started paragraph whose clock has not moved for this long (lib/silentPlay). */
export const CLOCK_STUCK_MS = SILENT_PLAY_MS
/** How often the provider samples the element while a paragraph is playing. */
export const WATCH_TICK_MS = 250
/** The 'audio_hb' trace interval. */
export const HB_EVERY_MS = 1_000
/** A gap this long between ticks means the page was frozen (screen locked,
 *  app switched): the clocks restart from the thaw instead of firing at once. */
export const FROZEN_GAP_MS = 5_000
/** An 'ended' this far short of the clip's duration did not play it out. */
export const ENDED_SHORT_SEC = 1
/** Retries per paragraph before parking it behind "Tap to hear". */
export const MAX_HEAL_RETRIES = 1

export type AudioFault = 'play_pending' | 'clock_stuck' | 'ended_early'

/** One playing paragraph, as the watch sees it. Mutated by assessPlay. */
export type PlayWatch = {
  key: string
  token: number
  item: string
  para: number
  /** Date.now() when play() was called / resolved (null = still pending). */
  calledAt: number
  startedAt: number | null
  lastT: number
  lastAdvAt: number
  lastTickAt: number
  lastHbAt: number
}

export function newPlayWatch(o: { key: string; token: number; item: string; para: number; now: number; t?: number }): PlayWatch {
  return {
    key: o.key, token: o.token, item: o.item, para: o.para,
    calledAt: o.now, startedAt: null, lastT: o.t ?? 0, lastAdvAt: o.now, lastTickAt: o.now, lastHbAt: 0,
  }
}

export type MediaSample = { currentTime: number; paused: boolean; ended: boolean; duration: number }

export type Assessment = { fault: AudioFault | null; frozenMs?: number }

/** Pure-ish: one tick. Updates the watch's clocks and says whether the
 *  paragraph is in trouble. */
export function assessPlay(w: PlayWatch, s: MediaSample, now: number): Assessment {
  const gap = now - w.lastTickAt
  w.lastTickAt = now
  const t = Number.isFinite(s.currentTime) ? s.currentTime : 0
  if (gap >= FROZEN_GAP_MS) {
    // The page was frozen: nothing could have been checked. Restart the
    // clocks from the thaw so a play iOS is about to resume gets its chance.
    if (w.startedAt == null) w.calledAt = now
    w.lastT = t
    w.lastAdvAt = now
    return { fault: null, frozenMs: gap }
  }
  if (w.startedAt == null) {
    return { fault: now - w.calledAt >= PLAY_PENDING_MS ? 'play_pending' : null }
  }
  if (s.ended) return { fault: null }
  if (t - w.lastT >= SILENT_PLAY_MIN_ADVANCE_SEC) {
    w.lastT = t
    w.lastAdvAt = now
    return { fault: null }
  }
  return { fault: now - w.lastAdvAt >= CLOCK_STUCK_MS ? 'clock_stuck' : null }
}

/** An 'ended' that did not play the clip out (a reload, a dead route). Only
 *  judged when the duration is known and long enough to tell. */
export function endedEarly(s: Pick<MediaSample, 'currentTime' | 'duration'>): boolean {
  const d = s.duration
  if (!Number.isFinite(d) || d <= ENDED_SHORT_SEC * 2) return false
  const t = Number.isFinite(s.currentTime) ? s.currentTime : 0
  return t < d - ENDED_SHORT_SEC
}

/** What to do about a fault on a paragraph that has already been retried
 *  `retries` times. */
export function healAction(retries: number): 'retry' | 'park_tap' {
  return retries < MAX_HEAL_RETRIES ? 'retry' : 'park_tap'
}

/** An element event belongs to the paragraph playing NOW only if it carries
 *  the current play token. Anything else is a leftover (a previous key, the
 *  chime, a reload) and must not drive the reader. */
export function isStaleEvent(token: number, current: number | null | undefined): boolean {
  return current == null || token !== current
}

const r3 = (x: number) => (Number.isFinite(x) ? Math.round(x * 1000) / 1000 : null)

/** The once-a-second 'audio_hb' payload. Small on purpose. */
export function hbPayload(
  w: PlayWatch,
  el: Pick<HTMLMediaElement, 'paused' | 'currentTime' | 'duration' | 'readyState' | 'networkState' | 'muted' | 'volume'>,
  ctxState: string | null,
  now: number,
): Record<string, unknown> {
  return {
    tts_key: w.key, item: w.item, para: w.para,
    paused: el.paused, currentTime: r3(el.currentTime), duration: r3(el.duration),
    readyState: el.readyState, networkState: el.networkState, muted: el.muted, volume: el.volume,
    ctxState, outRms: null,
    playPendingMs: w.startedAt == null ? now - w.calledAt : 0,
    stuckMs: w.startedAt == null ? 0 : now - w.lastAdvAt,
  }
}

/**
 * Hard-reset an element in place: drop its handlers, stop it, unload its
 * source and tear down its media pipeline (load() with no src). The NEXT src
 * gets a fresh pipeline bound to whatever the audio route is now.
 *
 * In place, not a `new Audio()`: on iOS the "may play" unlock belongs to the
 * element that was first played inside a tap, and a reset keeps it. A brand
 * new element is only made inside a tap (the provider's resume()).
 */
export function resetAudioElement(el: HTMLAudioElement | null): void {
  if (!el) return
  el.onended = null
  el.onpause = null
  try { el.pause() } catch { /* ignore */ }
  try {
    el.removeAttribute('src')
    el.load()
  } catch { /* ignore */ }
}
