/**
 * Jumping to a task through a CARD: the thread gets a task card with a
 * navigate-here button, followed once the task is known and confirmed.
 *
 * The client regex (lib/voiceNav) only catches exact commands. Everything
 * else — "let's jump over to the iOS thread", a task Neo just created, Neo
 * deciding to spin up a new thread — reaches the model, which resolves the
 * task and emits a thread card with `navigate: true`. The server keeps that
 * flag only when the target is readable by the thread's owner
 * (neo/web/routes/tasks.py _fill_thread_card), so a Go button can never be
 * pointed at someone else's task.
 *
 * This module decides, with no React and no audio:
 *  - which card is a navigation card, and where it goes;
 *  - which cards are FRESH in this session (arrived after the thread loaded)
 *    as opposed to history, a re-render or a reconnect replay;
 *  - whether one is OFFERED (hands-free on, fresh, never before);
 *  - each tick before the offer: wait for Neo to finish reading and the
 *    user to stop talking, then ask "Task N, <title>. Jump there?".
 *
 * The 1-second auto-click is gone. A card for the wrong task
 * (a hedged "two two nine four or whatever" taken literally) was followed
 * while Neo was still on paragraph 2 of 7. Now only a spoken yes (or a tap
 * on Go) moves you.
 */
import type { Msg } from './api'

/** Quiet time after Neo stops talking before "Jump there?" is asked. */
export const AUTO_NAV_QUIET_MS = 1000
/** A card older than this when first seen is history, never auto-followed. */
export const AUTO_NAV_FRESH_MS = 120_000
/** After a barge, "go" / "yes" still follows the card for this long. */
export const AUTO_NAV_REPLY_MS = 20_000
/** sessionStorage key holding the cards that already auto-navigated. */
export const AUTO_NAV_STORE_KEY = 'neo-autonav-done'
const STORE_CAP = 100

/** The task a navigation card goes to, or null when it is not one (a plain
 *  hub card, a card for this very thread, a junk target). */
export function navCardTarget(meta: unknown, current: number): number | null {
  if (!meta || typeof meta !== 'object') return null
  const m = meta as { type?: unknown; navigate?: unknown; task?: unknown }
  if (String(m.type ?? '').toLowerCase() !== 'thread') return null
  if (m.navigate !== true) return null
  const n = Number(m.task)
  if (!Number.isInteger(n) || n <= 0 || n === current) return null
  return n
}

/** The one short line hands-free says before a spoken jump: the person
 *  confirms to move on, or cancels. The title is cut to a few words: it's a check, not a read-out. */
export function askSpeech(task: number, title?: string | null): string {
  const words = (title || '').trim().replace(/\s+/g, ' ').split(' ').filter(Boolean)
  const short = words.slice(0, 7).join(' ').replace(/[.,;:!?]+$/, '')
  return short ? `Task ${task}, ${short}. Jump there?` : `Task ${task}. Jump there?`
}


/** Stable once-only key for one card ROW (a re-emit that moves the card
 *  is a new row, i.e. Neo asking again). */
export function autoNavKey(current: number, msg: Pick<Msg, 'id' | 'draft_id'>): string {
  return `${current}:${msg.id}:${msg.draft_id ?? ''}`
}

/**
 * Message ids seen so far in this mount → the new rows in `msgs`.
 *
 * `seen === null` is the FIRST load: everything in it is history, so it
 * becomes the baseline and nothing is fresh. After that a row is fresh only
 * when its id is new to this mount AND it was created recently — older-page
 * loads (scrolling up) and reconnect replays bring ids that are new to the
 * set but old in time.
 */
export function trackFresh(
  seen: ReadonlySet<Msg['id']> | null,
  msgs: readonly Msg[],
  nowMs: number,
): { seen: Set<Msg['id']>; fresh: Msg[] } {
  const next = new Set<Msg['id']>(seen ?? [])
  const fresh: Msg[] = []
  for (const m of msgs) {
    if (next.has(m.id)) continue
    next.add(m.id)
    if (seen === null) continue
    const at = typeof m.created_at === 'number' ? m.created_at * 1000 : NaN
    if (!Number.isFinite(at) || nowMs - at > AUTO_NAV_FRESH_MS) continue
    fresh.push(m)
  }
  return { seen: next, fresh }
}

type KV = Pick<Storage, 'getItem' | 'setItem'>

function readDone(store: KV | null | undefined): string[] {
  try {
    const raw = store?.getItem(AUTO_NAV_STORE_KEY)
    const v = raw ? JSON.parse(raw) : []
    return Array.isArray(v) ? v.filter(x => typeof x === 'string') : []
  } catch {
    return []
  }
}

/** Did this card already auto-navigate in this browser session? */
export function autoNavDone(store: KV | null | undefined, key: string): boolean {
  return readDone(store).includes(key)
}

/** Claim a card's single auto-navigation. True = this call claimed it. */
export function claimAutoNav(store: KV | null | undefined, key: string): boolean {
  const done = readDone(store)
  if (done.includes(key)) return false
  try {
    store?.setItem(AUTO_NAV_STORE_KEY, JSON.stringify([...done, key].slice(-STORE_CAP)))
  } catch { /* private mode: the in-memory guard still holds for this mount */ }
  return true
}

/** Should this card be offered ("Jump there?") at all? */
export function shouldAutoNav(p: {
  target: number | null
  handsFree: boolean
  fresh: boolean
  done: boolean
}): boolean {
  return p.target != null && p.handsFree && p.fresh && !p.done
}

const CANCEL = /^(?:(?:no|nope|ok(?:ay)?|alright),?\s+)?(?:no|nope|nah|no thank you|cancel|cancel that|don'?t|don'?t go|do not|stay|stay here|stay put|let'?s stay|no thanks|not now|never ?mind|hold on|hold up|wait|wait a (?:sec|second|minute)|stop)(?:\s+(?:please|thanks))?\s*[.!?]*$/i
const GO_NOW = /^(?:(?:ok(?:ay)?|alright|yes|yeah|yep|sure),?\s+)?(?:yes|yeah|yep|sure|go|go ahead|go there|go for it|do it|open it|let'?s go|let'?s do it|take me there|jump|jump there|jump to it|confirm|confirmed|correct|that'?s (?:it|right|the one)|right|ok(?:ay)?)(?:\s+(?:please|now))?\s*[.!?]*$/i

/** "Go to the task, please", "can you navigate me there?", "take me to it":
 *  a COMMAND to go to the thread a card just named, with no other target in
 *  it (sent to the model, each line took many seconds
 *  and the jump still needed another "yes"). Not a bare "yes" —
 *  that stays an answer, and only to a question that was asked. */
const DEICTIC_GO = /^(?:(?:ok(?:ay)?|alright|yes|yeah|yep|sure|so|and|now|then),?\s+)*(?:(?:can|could|would|will) you\s+|please\s+)?(?:go|jump|navigate(?:\s+me)?|take me|bring me|switch|head|hop|move me)(?:\s+(?:over|across|back))?(?:\s+(?:to|into))?\s+(?:there|it|that(?:\s+one)?|(?:the|that|this)\s+(?:task|thread|one))(?:,?\s+(?:please|now))*\s*[.!?]*$/i

export function isDeicticGo(raw: string): boolean {
  return DEICTIC_GO.test((raw || '').trim())
}

/** An utterance heard while a card's jump is pending: stand down, go now,
 *  or neither (ordinary speech — a barge, which also stands it down). */
export function classifyNavReply(raw: string): 'cancel' | 'go' | null {
  const t = (raw || '').trim()
  if (!t) return null
  if (CANCEL.test(t)) return 'cancel'
  if (GO_NOW.test(t)) return 'go'
  return null
}

export type AutoNavView = {
  /** The hands-free session is running. */
  active: boolean
  /** Neo is reading (a reply, an alert, any line). */
  speaking: boolean
  /** The user is talking, or their words are still being transcribed. */
  userTalking: boolean
}

/** 'wait' = not yet; 'ask' = say "Task N, <title>. Jump there?" now;
 *  'off' = hands-free stopped, drop the card. There is NO 'go': a card is
 *  only ever followed after a spoken yes (confirm-then-jump
 *  always — a card for the wrong task auto-followed mid-reply). */
export type AutoNavStep = 'wait' | 'ask' | 'off'

/**
 * One tick of a navigation card that arrived while hands-free runs. It waits
 * until Neo has finished reading (or was barged) and the user is not talking,
 * plus ~1s of quiet, and then asks — never mid-sentence, never on a timer
 * that ends in a jump.
 */
export function stepAutoNav(p: {
  now: number
  quietSince: number | null
  view: AutoNavView
}): AutoNavStep {
  const { view } = p
  if (!view.active) return 'off'
  if (view.userTalking || view.speaking) return 'wait'
  if (p.quietSince == null || p.now - p.quietSince < AUTO_NAV_QUIET_MS) return 'wait'
  return 'ask'
}
