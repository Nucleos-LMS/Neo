/**
 * The room's background level, learned while Neo is NOT talking, so "speech"
 * and "silence" are measured against the room rather than fixed numbers.
 *
 * With fixed thresholds (speech > 0.035, silence < 0.022) a car or an air
 * conditioner on speaker never read as silence: after any interruption the
 * capture "heard speech" forever, never ended, and the reply that was cut off
 * never resumed (Avery: "it keeps triggering ... and then just not
 * continuing").
 *
 * An asymmetric EMA: falls fast (300ms) toward quieter frames, rises slowly
 * (3s) toward louder ones, and ignores frames far above it (a voice). That
 * settles near a low percentile of the room — the steady hum, not the words.
 */
export const SPEECH_RMS = 0.035
export const SILENCE_RMS = 0.022
export const AMBIENT_MAX = 0.15
const SPEECH_OVER = 2.2
const SILENCE_OVER = 1.6
const IGNORE_OVER = 8

export type Ambient = { level: number }

export function newAmbient(): Ambient {
  return { level: 0.008 }
}

export function stepAmbient(a: Ambient, rms: number, dt: number): void {
  if (rms > a.level * IGNORE_OVER && rms > SPEECH_RMS) return
  const tau = rms < a.level ? 300 : 3000
  a.level += (rms - a.level) * Math.min(1, dt / tau)
  a.level = Math.min(AMBIENT_MAX, Math.max(0.002, a.level))
}

/** Above this is a voice. */
export function speechRms(a: Ambient): number {
  return Math.max(SPEECH_RMS, a.level * SPEECH_OVER)
}

/** Below this is silence (the room's hum counts as silence). */
export function silenceRms(a: Ambient): number {
  return Math.max(SILENCE_RMS, a.level * SILENCE_OVER)
}
