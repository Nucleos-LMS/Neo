/**
 * The spoken "on it" for a hands-free send that Neo has not started answering
 * yet (Avery: "the first spoken reply comes 1-5s after
 * I stop talking").
 *
 * Measured: from send to the first
 * word, the real reply took 3s (fast lane) to 87s. The brain's first block
 * takes 4-21s on a warm session and over two minutes on a cold one. Most of
 * that silence can't be made shorter from the browser, but it doesn't have to
 * be silent: if Neo hasn't started talking by WAIT_ACK_MS after the send,
 * hands-free says one short line, and says one more if the wait drags past
 * WAIT_STILL_MS.
 *
 * The lines never claim anything happened. They say "I heard you", nothing
 * about the answer. They are never thread items, they don't stop the reply
 * latency clock (the call's latency sample measures the real reply), and they
 * are skipped whenever the person is talking or Neo is already speaking.
 */

/** The worst case the bar allows from the end of speech to the first sound. */
export const FIRST_SPOKEN_BAR_MS = 5_000
/** The longest a short line takes to synthesise and start playing. In the
 *  11-19..11-26 recordings tts_started.latencyMs for a voice-say line was
 *  p50 189ms / p95 423ms (n=23), and p95 1.5s across every item (n=430);
 *  2s leaves headroom for a phone on cellular. */
export const TTS_START_BUDGET_MS = 2_000
/** When to say the first line if the reply hasn't started. The server fast
 *  lane answers conversational turns in ~1-3s, so waiting this long lets a
 *  real answer go first when it can. */
export const WAIT_ACK_MS = 2_000
/** A second, different line for a long wait (a cold session, a tool run). */
export const WAIT_STILL_MS = 15_000

export const WAIT_ACK_PREFIX = 'voice-say-wait-'

const FIRST = ['On it.', 'Got it, one sec.', 'Okay, working on it.']
const STILL = ['Still working on it.', 'Still on it, almost there.']

/** Which line, if any, to say now. `said` is how many lines this send has had. */
export function waitAckStep(p: {
  sinceSendMs: number
  said: number
  /** Neo started speaking since the send (any item, including this line). */
  replied: boolean
  /** The user is talking, or words are still being transcribed. */
  userTalking: boolean
  speaking: boolean
}): 'first' | 'still' | null {
  if (p.replied || p.userTalking || p.speaking) return null
  if (p.said === 0 && p.sinceSendMs >= WAIT_ACK_MS) return 'first'
  if (p.said === 1 && p.sinceSendMs >= WAIT_STILL_MS) return 'still'
  return null
}

/** The words for `step`, rotated by `n` so the line isn't the same every time. */
export function waitAckText(step: 'first' | 'still', n: number): string {
  const list = step === 'first' ? FIRST : STILL
  return list[Math.abs(n) % list.length]
}

export function isWaitAck(id: string): boolean {
  return id.startsWith(WAIT_ACK_PREFIX)
}
