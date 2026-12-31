import { useSyncExternalStore } from 'react'

/**
 * Hands-free auto-send countdown, as a tiny external store + pure math.
 *
 * Auto-send fires after AUTO_SEND_SILENCE_MS of silence with words buffered
 * (HandsFreeProvider). Avery: "the auto send can show a progress
 * bar around the send button as it counts to three". The provider's frame
 * loop decides when the countdown is ARMED and publishes when it began; the
 * composer's Send button draws a ring from that. Writes happen only on
 * arm/disarm transitions, so nothing re-renders at frame rate except the ring.
 *
 * Arming mirrors the auto-send condition exactly, so the ring fills to full at
 * the instant the send fires. Anything that cancels the send (new speech, a
 * keystroke — typed text never auto-sends, Neo starting to read) disarms it.
 * Auto-send only ever sends the BUFFER: it never approves or sends a card.
 */
export type Countdown = { startedAt: number; durationMs: number }

/** Mic-mode (plain dictation) auto-send waits as long as hands-free's silence
 *  countdown (HandsFreeProvider AUTO_SEND_SILENCE_MS), so the ring fills at
 *  the same pace in both modes (lib/dictationAutoSend). */
export const DICTATION_AUTO_SEND_MS = 3_000

/** The exact auto-send precondition, minus the elapsed time. */
export function countdownArmed(s: {
  active: boolean
  capturing: boolean
  sawSpeech: boolean
  buffer: string
  typed: boolean
}): boolean {
  return s.active && s.capturing && !s.sawSpeech && !!s.buffer.trim() && !s.typed
}

/** 0..1 of the way to the send. */
export function countdownProgress(c: Countdown | null, now: number): number {
  if (!c || !(c.durationMs > 0)) return 0
  const p = (now - c.startedAt) / c.durationMs
  return Number.isFinite(p) ? Math.max(0, Math.min(1, p)) : 0
}

/** stroke-dashoffset for an SVG circle of circumference `circ` at `progress`. */
export function ringDashOffset(progress: number, circ: number): number {
  const p = Math.max(0, Math.min(1, Number.isFinite(progress) ? progress : 0))
  return circ * (1 - p)
}

/**
 * One frame's decision. `elapsedMs` is how long the silence that counts toward
 * the send has already lasted (the ring may start part-filled when the buffer
 * lands mid-silence — it shows the truth, not a fresh 3s). Keeps the existing
 * countdown while still armed, so the start doesn't drift frame to frame.
 */
export function nextCountdown(
  cur: Countdown | null,
  armed: boolean,
  now: number,
  elapsedMs: number,
  durationMs: number,
): Countdown | null {
  if (!armed) return null
  if (cur) return cur
  return { startedAt: now - Math.max(0, elapsedMs), durationMs }
}

let current: Countdown | null = null
const subs = new Set<() => void>()

export function setAutoSendCountdown(c: Countdown | null): void {
  if (c === current) return
  current = c
  subs.forEach(f => f())
}

export function getAutoSendCountdown(): Countdown | null {
  return current
}

export function subscribeAutoSendCountdown(f: () => void): () => void {
  subs.add(f)
  return () => { subs.delete(f) }
}

export function useAutoSendCountdown(): Countdown | null {
  return useSyncExternalStore(subscribeAutoSendCountdown, getAutoSendCountdown, getAutoSendCountdown)
}
