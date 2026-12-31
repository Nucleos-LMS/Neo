/**
 * Spoken acknowledgments for a confirmed card action (Avery:
 * "Great. Shipping." / "Approve and ship. Sent.").
 *
 * Everything is derived from the words on the button that was confirmed —
 * no table of card types. "Approve & ship" → "Shipping." now, "Approved."
 * when the card accepts it, "Shipped." when it lands. A word we can't make a
 * verb of falls back to "On it." / "Done.".
 *
 * The OUTCOME is read off the card itself (`classifyOutcome` over two DOM
 * snapshots), never assumed: a new error line is a failure, a new success
 * word or the pressed control giving way to a settled card is a success, a
 * spinner / "Sending…" is still going. Nothing here claims success early.
 */

/* ------------------------------------------------------------------ */
/* Verb forms                                                          */
/* ------------------------------------------------------------------ */

const IRREGULAR: Record<string, [ing: string, past: string]> = {
  send: ['sending', 'sent'],
  buy: ['buying', 'bought'],
  pay: ['paying', 'paid'],
  run: ['running', 'ran'],
  submit: ['submitting', 'submitted'],
  transfer: ['transferring', 'transferred'],
  forward: ['forwarding', 'forwarded'],
  deliver: ['delivering', 'delivered'],
  cancel: ['cancelling', 'cancelled'],
  get: ['getting', 'got'],
  put: ['putting', 'put'],
  set: ['setting', 'set'],
  begin: ['beginning', 'begun'],
  sign: ['signing', 'signed'],
  check: ['checking', 'checked'],
  checkout: ['checking out', 'checked out'],
  retry: ['retrying', 'retried'],
  reply: ['replying', 'replied'],
  copy: ['copying', 'copied'],
  open: ['opening', 'opened'],
  ask: ['asking', 'asked'],
  make: ['making', 'made'],
  do: ['doing', 'done'],
  take: ['taking', 'taken'],
  give: ['giving', 'given'],
  hold: ['holding', 'held'],
  keep: ['keeping', 'kept'],
  leave: ['leaving', 'left'],
  write: ['writing', 'written'],
  find: ['finding', 'found'],
  undo: ['undoing', 'undone'],
  redo: ['redoing', 'redone'],
  resend: ['resending', 'resent'],
  refund: ['refunding', 'refunded'],
  ship: ['shipping', 'shipped'],
}

/** Words that are on buttons but are not actions to narrate. */
const NOT_VERBS = new Set([
  'yes', 'no', 'ok', 'okay', 'more', 'less', 'next', 'back', 'details', 'again', 'now',
  'all', 'the', 'a', 'an', 'to', 'it', 'this', 'that', 'and', 'or', 'of', 'for', 'with',
  'new', 'neo', 'echo', 'email', 'draft', 'card', 'here', 'there', 'later', 'today',
])

const VOWEL = /[aeiou]/

/** Regular English -ing / -ed, with the single-syllable CVC doubling
 *  (ship → shipping/shipped; edit stays editing/edited). */
function regular(v: string): [string, string] {
  if (/ie$/.test(v)) return [v.slice(0, -2) + 'ying', v + 'd']
  if (/[^aeiou]y$/.test(v)) return [v + 'ing', v.slice(0, -1) + 'ied']
  if (/ee$/.test(v)) return [v + 'ing', v + 'd']
  if (/e$/.test(v)) return [v.slice(0, -1) + 'ing', v + 'd']
  const syllables = (v.match(/[aeiouy]+/g) ?? []).length
  if (syllables === 1 && /[^aeiou][aeiou][^aeiouwxy]$/.test(v)) {
    const d = v + v[v.length - 1]
    return [d + 'ing', d + 'ed']
  }
  return [v + 'ing', v + 'ed']
}

/** -ing / past of one word, or null when it isn't a verb we'll narrate. */
export function verbForms(word: string): { ing: string; past: string } | null {
  const w = (word || '').toLowerCase().replace(/[^a-z]/g, '')
  if (w.length < 2 || NOT_VERBS.has(w) || !VOWEL.test(w)) return null
  if (w.length > 4 && (/ing$/.test(w) || /[^e]ed$/.test(w))) return null // already a status word ("Sending…")
  const [ing, past] = IRREGULAR[w] ?? regular(w)
  return { ing, past }
}

/** The action verbs named by a button label, in order: "Approve & ship
 *  again" → [approve, ship]; "Check out" → [checkout]; "Send" → [send].
 *  Only words that stand at the start or right after an and/&/+ count, so
 *  "Ask Neo to resolve" is [ask], not [ask, resolve]. */
export function actionVerbs(label: string): string[] {
  const words = (label || '')
    .replace(/[·•|—–(:].*$/, '') // "Schedule · Nov 20" → "Schedule"
    .replace(/&|\+/g, ' and ')
    .toLowerCase()
    .replace(/\bcheck\s+out\b/g, 'checkout')
    .split(/[^a-z]+/)
    .filter(Boolean)
  const out: string[] = []
  for (let i = 0; i < words.length; i++) {
    if (i === 0 || words[i - 1] === 'and') {
      if (verbForms(words[i])) out.push(words[i])
    }
  }
  return out
}

function cap(s: string): string {
  return s ? s[0].toUpperCase() + s.slice(1) : s
}

export type AckTexts = {
  /** Spoken the moment the yes lands: "Shipping." / "Sending." / "On it." */
  start: string
  /** The card took it but it's still running (only for two-step labels like
   *  "Approve & ship"): "Approved." — null when there is no such step. */
  accepted: string | null
  /** The card shows it done: "Shipped." / "Sent." / "Done." */
  done: string
}

/** What to say for a confirmed press of `label`. */
export function ackTexts(label: string): AckTexts {
  const vs = actionVerbs(label)
  if (!vs.length) return { start: 'On it.', accepted: null, done: 'Done.' }
  const first = verbForms(vs[0])!
  const last = verbForms(vs[vs.length - 1])!
  return {
    start: `${cap(last.ing)}.`,
    accepted: vs.length > 1 ? `${cap(first.past)}.` : null,
    done: `${cap(last.past)}.`,
  }
}

/** "That didn't go through: <reason>." — the reason trimmed to a sentence. */
export function failureText(reason?: string | null): string {
  const r = shortReason(reason)
  return r ? `That didn't go through: ${r}.` : "That didn't go through."
}

export function shortReason(reason?: string | null, maxWords = 14): string {
  let t = (reason || '').replace(/\s+/g, ' ').trim()
  if (!t) return ''
  const sentence = t.match(/^(.+?[.!?])(?:\s|$)/)
  if (sentence) t = sentence[1]
  const words = t.split(' ')
  if (words.length > maxWords) t = words.slice(0, maxWords).join(' ')
  return t.replace(/[.!?…\s]+$/, '')
}

/** The ack for leaving a card alone. */
export const SKIPPED_ACK = 'Okay, skipped.'
export const CANCELLED_ACK = 'Cancelled.'

/* ------------------------------------------------------------------ */
/* Outcome, read off the card                                          */
/* ------------------------------------------------------------------ */

/** What a card looked like at one instant (see cardVoice `snapshotCard`). */
export type CardSnap = {
  /** The card root is still in the document. */
  present: boolean
  /** The pressed control is still in the card, enabled. */
  controlLive: boolean
  /** A spinner, aria-busy, or a disabled "…ing…" button. */
  busy: boolean
  /** Texts of error lines (role=alert, .text-red, data-voice-error). */
  errors: string[]
  /** Count of each success word in the card's text. */
  successes: Record<string, number>
  /** A card that states its own outcome (`data-voice-status`: pending |
   *  accepted | done | failed | idle) is believed over every heuristic. */
  status?: string | null
  statusReason?: string | null
}

export type Outcome =
  | { kind: 'pending' }
  | { kind: 'accepted' }
  | { kind: 'done' }
  | { kind: 'failed'; reason: string }
  | { kind: 'gone' }

export const SUCCESS_WORDS =
  /\b(sent|approved|shipped|published|promoted|posted|scheduled|saved|deleted|discarded|booked|confirmed|submitted|completed|archived|purchased|ordered|paid|done)\b/gi

export function successCounts(text: string): Record<string, number> {
  const out: Record<string, number> = {}
  for (const m of (text || '').matchAll(SUCCESS_WORDS)) {
    const k = m[1].toLowerCase()
    out[k] = (out[k] ?? 0) + 1
  }
  return out
}

/** How the card changed since the press. A card that declares its status
 *  is taken at its word (only a CHANGE counts — a card that was already
 *  'failed' before this press is not this press failing). Otherwise:
 *  a fresh error line is a failure; anything busy (spinner, "Sending…") is
 *  still pending; a settled card whose pressed control gave way, or that
 *  grew a success word, is done. 'accepted' only ever comes from a card
 *  saying so — a local spinner is not the server agreeing. A card that
 *  vanished is 'gone': we can't tell, so nothing is claimed. */
export function classifyOutcome(before: CardSnap, after: CardSnap): Outcome {
  if (!after.present) return { kind: 'gone' }
  const seen = new Set(before.errors)
  const fresh = after.errors.find(e => e && !seen.has(e))
  if (after.status != null) {
    if (after.status !== before.status) {
      if (after.status === 'done') return { kind: 'done' }
      if (after.status === 'failed') return { kind: 'failed', reason: after.statusReason || fresh || '' }
      if (after.status === 'accepted') return fresh ? { kind: 'failed', reason: fresh } : { kind: 'accepted' }
    }
    return fresh && after.status !== 'accepted' ? { kind: 'failed', reason: fresh } : { kind: 'pending' }
  }
  if (fresh) return { kind: 'failed', reason: fresh }
  if (after.busy) return { kind: 'pending' }
  const grew = Object.entries(after.successes).some(([k, n]) => n > (before.successes[k] ?? 0))
  if (grew || !after.controlLive) return { kind: 'done' }
  return { kind: 'pending' }
}
