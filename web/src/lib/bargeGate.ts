/**
 * Barge-in detector: is the person talking OVER Neo's voice?
 *
 * History. A fixed RMS of 0.06 missed a normal voice on an iPhone (the
 * voice-processing mic is turned down hard under its own playback), so it
 * became adaptive with a 0.06 CAP and a 60ms trip. That cap was
 * the next bug: on speaker in a car or under an air conditioner the room
 * alone, and Neo's own voice leaking back from the speaker, sit above 0.06 —
 * replies cut off ~500ms in, every time (Avery: "it'll do the first
 * five hundred milliseconds ... cut off instantly").
 *
 * So the gate now measures what it hears while Neo talks two ways and has to
 * clear BOTH:
 *  - floor: the mean residue (slow EMA, quiet-ish frames only), x BARGE_RATIO;
 *  - peak:  the loudest the residue gets (Neo's own louder syllables leak back
 *           far above the mean), x BARGE_PEAK_RATIO.
 * It is seeded from the room level heard while Neo was quiet (lib/ambient), so
 * steady car or AC noise is never mistaken for a voice, and the cap is high
 * enough that a loud room just makes it stricter instead of always tripping.
 */
export const BARGE_MIN_RMS = 0.028
export const BARGE_MAX_RMS = 0.25
export const BARGE_RATIO = 2.5
export const BARGE_PEAK_RATIO = 1.4
/** Sustained speech before Neo stops. 60ms tripped on a single leaked
 *  syllable of Neo's own voice; a real talk-over is far longer than 100ms. */
export const BARGE_TRIP_MS = 100
/** Listen-only lead-in once sound starts (every paragraph): learn, never trip. */
export const BARGE_LEARN_MS = 350

export type BargeGate = { floor: number; peak: number; voicedMs: number; elapsedMs: number }

/** `ambient`: the room level heard while Neo was quiet (lib/ambient). */
export function newBargeGate(ambient = 0): BargeGate {
  const seed = Math.min(BARGE_MAX_RMS, Math.max(0.008, ambient))
  return { floor: seed, peak: seed, voicedMs: 0, elapsedMs: 0 }
}

export function bargeThreshold(g: BargeGate): number {
  return Math.min(BARGE_MAX_RMS, Math.max(BARGE_MIN_RMS, g.floor * BARGE_RATIO, g.peak * BARGE_PEAK_RATIO))
}

/** Feed one analyser frame; true = they're talking over us, stop now. */
export function stepBargeGate(g: BargeGate, rms: number, dt: number): boolean {
  g.elapsedMs += dt
  const thr = bargeThreshold(g)
  const learning = g.elapsedMs <= BARGE_LEARN_MS
  const voiced = !learning && rms > thr
  // Peak: fast attack while learning or under the bar, slow attack on voiced
  // frames (Neo's own sustained loud passage still teaches it, a person's
  // short talk-over barely moves it), slow decay.
  const r = Math.min(rms, BARGE_MAX_RMS)
  if (r > g.peak) g.peak += (r - g.peak) * Math.min(1, dt / (voiced ? 1000 : 200))
  else g.peak *= Math.exp(-dt / 2500)
  if (!voiced) {
    // Mean residue (slow EMA). Only unvoiced frames teach it.
    g.floor += (r - g.floor) * Math.min(1, dt / 400)
    // Decay rather than reset: real speech dips between syllables.
    g.voicedMs = Math.max(0, g.voicedMs - dt)
    return false
  }
  g.voicedMs += dt
  return g.voicedMs >= BARGE_TRIP_MS
}
