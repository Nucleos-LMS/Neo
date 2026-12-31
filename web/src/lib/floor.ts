/**
 * Whether the person has the floor, so a newly arrived reply must WAIT rather
 * than be read aloud now (Avery: "you shouldn't start talking — if
 * you wanna talk while I'm talking, wait till I finish, and then say it").
 *
 * They hold it while any of these is true:
 *  - speaking:          voice detected in the current capture (mid-sentence);
 *  - interrupted:       they barged in and haven't sent yet;
 *  - pendingUtterances: a sentence they just finished is still transcribing;
 *  - buffer:            words are waiting on "send" / auto-send — a pause
 *                       between sentences is not an invitation to talk.
 *  - recent voice:      they spoke within QUIET_BEFORE_SPEAKING_MS. A gap of a
 *                       few hundred ms is a breath, not a turn ending
 *                       (Avery: a long reply "shoved right up
 *                       there in the middle of me giving you instructions").
 * The floor comes back on send (or "scratch that") AND real quiet, and
 * anything that arrived meanwhile is read then.
 */
export const QUIET_BEFORE_SPEAKING_MS = 2_000
/** After a barge that produced nothing, resume after this much quiet — a
 *  sneeze or a bump in the road shouldn't cost two seconds of dead air. */
export const BARGE_NOISE_QUIET_MS = 1_000

export function holdsFloor(s: {
  speaking: boolean
  interrupted: boolean
  pendingUtterances: number
  buffer: string
  /** ms since voice was last heard on the mic (Infinity if never). */
  quietMs?: number
}): boolean {
  return (
    s.speaking ||
    s.interrupted ||
    s.pendingUtterances > 0 ||
    s.buffer.trim() !== '' ||
    (s.quietMs ?? Infinity) < QUIET_BEFORE_SPEAKING_MS
  )
}

/**
 * May a direct ANSWER to what the person just said ("Shipping." right after
 * their "yes") play now? It is their turn's reply, so the quiet window and
 * the buffer don't hold it — but if they are already mid-sentence again, or
 * another sentence is behind the one being answered (the answered one is
 * itself still counted in `pendingUtterances`), it waits like anything else.
 */
export function mayAnswerNow(s: { speaking: boolean; pendingUtterances: number }): boolean {
  return !s.speaking && s.pendingUtterances <= 1
}

/**
 * Did an interruption turn out to be nothing? The barge gate trips on ~60ms
 * of sound over the playback residue, so a cough, a "mm", a door or road
 * noise can trip it. A real barge leaves evidence soon after: speech in the
 * capture, a sentence transcribing, words in the buffer. A false one leaves
 * none, and without this check it kept the floor until the next SEND — the
 * reply it cut off (and anything after) was never read, and the only way to
 * hear it was the post's own play button (Avery: "auto-read
 * sometimes does not start").
 */
export function bargeWasNoise(s: {
  interrupted: boolean
  speaking: boolean
  pendingUtterances: number
  buffer: string
  quietMs?: number
}): boolean {
  return (
    s.interrupted &&
    !s.speaking &&
    s.pendingUtterances === 0 &&
    s.buffer.trim() === '' &&
    (s.quietMs ?? Infinity) >= BARGE_NOISE_QUIET_MS
  )
}
