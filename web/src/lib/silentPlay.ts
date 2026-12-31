/**
 * The "speaking over silence" guard.
 *
 * After a jump to another thread, play() can RESOLVE — the recorder logs
 * tts_started — and then nothing comes out of the speakers for several
 * seconds. The engine sat in 'speaking' / barge mode the whole time: not reading, not
 * listening. A resolved play() promise only means the element accepted the
 * request; on iOS (a route change, an element handed across a remount, an
 * unlock play aborted by the real one) the clock can stay frozen at 0.
 *
 * So once a paragraph reports started, its audio clock must actually move
 * within SILENT_PLAY_MS. If it does not, the read is abandoned, the facts go
 * to the recorder, and the engine goes back to LISTENING — never left in
 * 'speaking' with no sound.
 */

/** How long a started paragraph may sit without its clock moving. */
export const SILENT_PLAY_MS = 1500
/** Less clock movement than this counts as "not playing". */
export const SILENT_PLAY_MIN_ADVANCE_SEC = 0.05

export type PlayClock = Pick<HTMLMediaElement, 'currentTime' | 'ended' | 'paused'>

export type SilentInfo = {
  /** Clock when the watch was armed / when it fired (seconds). */
  startAt: number
  at: number
  paused: boolean
}

/** Pure: did the clock fail to move? `ended` is success (a very short clip). */
export function isSilent(el: PlayClock, startAt: number): boolean {
  if (el.ended) return false
  const now = Number.isFinite(el.currentTime) ? el.currentTime : 0
  return now - startAt < SILENT_PLAY_MIN_ADVANCE_SEC
}

/**
 * Watch one started paragraph. `alive` is false once this paragraph is no
 * longer the one playing (it ended, was barged, the session stopped) — then
 * the watch does nothing. Returns a cancel function.
 */
export function watchSilentPlay(
  el: PlayClock,
  opts: {
    alive: () => boolean
    onSilent: (info: SilentInfo) => void
    ms?: number
    setTimer?: (fn: () => void, ms: number) => unknown
    clearTimer?: (h: unknown) => void
  },
): () => void {
  const startAt = Number.isFinite(el.currentTime) ? el.currentTime : 0
  const set = opts.setTimer ?? ((fn, ms) => window.setTimeout(fn, ms))
  const clear = opts.clearTimer ?? (h => window.clearTimeout(h as number))
  let off = false
  const h = set(() => {
    if (off || !opts.alive()) return
    if (!isSilent(el, startAt)) return
    opts.onSilent({ startAt, at: Number.isFinite(el.currentTime) ? el.currentTime : 0, paused: el.paused })
  }, opts.ms ?? SILENT_PLAY_MS)
  return () => {
    off = true
    clear(h)
  }
}
