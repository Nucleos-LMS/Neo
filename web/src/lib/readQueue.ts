import { holdsFloor } from './floor'
import type { Speakable } from './speakable'

/**
 * What hands-free reads next ON ITS OWN (a reply landed, an alert from another
 * thread arrived), or null when it must wait.
 *
 * The floor rule decides first (lib/floor): while you hold it, nothing new is
 * read — not a reply, not a cross-thread alert. Otherwise the first unread
 * item in queue order, which puts an alert (appended at the end) after the
 * item being read and after anything this thread still has to say.
 */
export function nextToRead(
  items: Speakable[],
  spoken: ReadonlySet<string>,
  floor: Parameters<typeof holdsFloor>[0],
): Speakable | null {
  if (holdsFloor(floor)) return null
  return items.find(it => !spoken.has(it.id)) ?? null
}

/** A cursor parked by a REAL interjection resumes on its own only this long;
 *  older than this, Neo asks first ("Want me to pick up where I left off?"). */
export const RESUME_STALE_MS = 10 * 60_000

export type ParkedState = {
  /** Noise cut it off: resume as soon as the floor is free. */
  auto: boolean
  /** Ask "pick up where I left off?" once caught up. */
  offer: boolean
  /** A real message cut it off: resume once that message is out and the
   *  floor is free — BEFORE anything newer (Avery: "I reply to
   *  paragraph two, then I want you to resume from where you were"). */
  afterSend?: boolean
  /** Date.now() when it was parked. */
  parkedAt?: number
}

export type NextRead<T> =
  | { kind: 'ack' }
  | { kind: 'resume'; why: 'noise' | 'interjection' }
  | { kind: 'item'; item: T }
  | { kind: 'offer' }
  | null

/**
 * What readNextIfFree does, in order: nothing while you hold the floor; a
 * queued card-action ack; a reply parked by noise or by your interjection
 * (it was mid-sentence — it goes first, the newer messages after it); the
 * next unread item; and only for a STALE parked reply, the spoken offer.
 */
export function pickNextRead<T extends Speakable>(o: {
  hasAck: boolean
  parked: ParkedState | null
  items: T[]
  spoken: ReadonlySet<string>
  floor: Parameters<typeof holdsFloor>[0]
  now: number
  /** The parked reply is no longer in the thread being read (they moved
   *  elsewhere): ask, don't barge back in. */
  navigatedAway?: boolean
}): NextRead<T> {
  if (holdsFloor(o.floor)) return null
  if (o.hasAck) return { kind: 'ack' }
  const p = o.parked
  if (p?.auto) return { kind: 'resume', why: 'noise' }
  const fresh = !!p?.afterSend && !o.navigatedAway && o.now - (p.parkedAt ?? o.now) < RESUME_STALE_MS
  if (fresh) return { kind: 'resume', why: 'interjection' }
  const item = o.items.find(it => !o.spoken.has(it.id))
  if (item) return { kind: 'item', item }
  if (p?.offer || p?.afterSend) return { kind: 'offer' }
  return null
}
