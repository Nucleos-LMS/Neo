import { useSyncExternalStore } from 'react'

/**
 * The hands-free input level, as a tiny external store.
 *
 * The bar draws a live meter so you SEE it hearing you. The
 * level changes 20-50 times a second; putting it in the provider's context
 * value would re-render every SpeakButton in the thread at that rate. Only the
 * meter subscribes here, and writes are throttled to ~10/s.
 */
const NOTIFY_EVERY_MS = 80

let level = 0
let lastNotify = 0
const subs = new Set<() => void>()

/** `now` is injectable for tests. Peak-holds between notifications so a short
 *  syllable isn't lost to the throttle. */
export function setMicLevel(v: number, now: number = performance.now()): void {
  const x = Math.max(0, Math.min(1, Number.isFinite(v) ? v : 0))
  if (now - lastNotify < NOTIFY_EVERY_MS) {
    pending = Math.max(pending, x)
    return
  }
  level = Math.max(pending, x)
  pending = 0
  lastNotify = now
  subs.forEach(f => f())
}
let pending = 0

export function resetMicLevel(): void {
  level = 0
  pending = 0
  lastNotify = 0
  subs.forEach(f => f())
}

export function getMicLevel(): number {
  return level
}

export function subscribeMicLevel(f: () => void): () => void {
  subs.add(f)
  return () => { subs.delete(f) }
}

export function useMicLevel(): number {
  return useSyncExternalStore(subscribeMicLevel, getMicLevel, getMicLevel)
}

/** RMS (0..~0.3 for speech) → 0..1 for a meter: speech should fill most of it. */
export function meterFill(rms: number): number {
  return Math.max(0, Math.min(1, Math.sqrt(Math.max(0, rms) / 0.12)))
}
