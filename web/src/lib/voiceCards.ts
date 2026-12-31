/**
 * Acting on a thread's cards BY VOICE, in hands-free mode: the person gives the
 * send approval by voice, for a card earlier in the thread that is still open.
 *
 * The human is still the one approving. Neo never decides to send: the
 * owner says which card, Neo reads back exactly what will happen, and only
 * an explicit spoken "yes" / "confirm" fires it — through the SAME endpoint
 * the card's own button calls (POST /tasks/N/drafts/<id>/send; for a selfmod
 * card that endpoint IS Approve & ship). Silence never confirms: auto-send
 * only ever posts the composer buffer, never a card.
 *
 * Pure functions only, so the matching rules are testable without audio.
 */
import type { Msg, DraftMeta } from './api'
import { cardHeadline } from './selfmod'

/** Card types whose button can be pressed by voice. */
const VOICE_TYPES = new Set([
  'email', 'slack', 'teams', 'imessage', 'calendar', 'event',
  'buffer', 'youtube', 'social_delete', 'social-delete', 'selfmod',
])
/** Open cards that need the screen (pick a slot, check out, …). They are
 *  listed so "what's waiting on me" is complete, but never acted on by voice. */
const SCREEN_TYPES = new Set(['schedule', 'cart'])

export type VoiceCard = {
  draftId: string
  type: string
  /** What Neo says when naming this card. */
  label: string
  /** The verb for the confirm prompt: "Send", "Publish", "Approve and ship". */
  verb: string
  /** True when this card can only be finished on screen. */
  screenOnly: boolean
  /** Lower-cased words the owner might use to name it ("robin", "agreement"). */
  keywords: string
}

function asList(v: unknown): string[] {
  if (Array.isArray(v)) return v.map(x => String(x)).filter(Boolean)
  if (typeof v === 'string' && v.trim()) return [v.trim()]
  return []
}

/** "jane.doe@example.com" → "jane doe" (spoken, and matchable). */
function personName(addr: string): string {
  const m = addr.match(/^\s*"?([^"<]+?)"?\s*<[^>]+>\s*$/)
  if (m) return m[1].trim()
  const local = addr.split('@')[0] || addr
  return local.replace(/[._-]+/g, ' ').trim()
}

function describe(meta: DraftMeta): { label: string; verb: string } {
  const type = String(meta.type ?? 'email').toLowerCase()
  const to = asList(meta.to).map(personName).join(', ')
  switch (type) {
    case 'email':
      return {
        label: [`the email${to ? ` to ${to}` : ''}`, meta.subject ? `about ${meta.subject}` : '']
          .filter(Boolean).join(' '),
        verb: 'Send',
      }
    case 'slack': case 'teams': case 'imessage': {
      const what = type === 'imessage' ? 'text' : type === 'teams' ? 'Teams post' : 'Slack message'
      const dest = to || (meta.channel ? String(meta.channel) : '')
      return { label: `the ${what}${dest ? ` to ${dest}` : ''}`, verb: 'Send' }
    }
    case 'calendar': case 'event':
      return { label: `the calendar invite${meta.title ? ` for ${meta.title}` : ''}`, verb: 'Send' }
    case 'buffer':
      return { label: 'the social post', verb: 'Publish' }
    case 'youtube':
      return { label: `the YouTube upload${meta.title ? ` ${meta.title}` : ''}`, verb: 'Publish' }
    case 'social_delete': case 'social-delete':
      return { label: 'the social post deletion', verb: 'Delete' }
    case 'selfmod': {
      const branch = String(meta.branch ?? '')
      const head = branch
        ? cardHeadline(branch, meta.title as string | undefined, asList(meta.commits),
            meta.title_from as string | undefined)
        : String(meta.title ?? 'a change')
      return { label: `the approval card, ${head}`, verb: 'Approve and ship' }
    }
    case 'schedule':
      return { label: `the scheduling card${meta.title ? ` for ${meta.title}` : ''}`, verb: 'Book' }
    case 'cart':
      return { label: 'the shopping cart', verb: 'Check out' }
    default:
      return { label: 'a card', verb: 'Send' }
  }
}

/** Every card in the thread still waiting on the owner, oldest first. */
export function openCards(messages: Msg[]): VoiceCard[] {
  const out: VoiceCard[] = []
  const seen = new Set<string>()
  for (const m of messages) {
    if (m.kind !== 'draft' || !m.draft_id || !m.draft_meta) continue
    const meta = m.draft_meta
    const type = String(meta.type ?? 'email').toLowerCase()
    if (!VOICE_TYPES.has(type) && !SCREEN_TYPES.has(type)) continue
    if (meta.sent || meta.superseded_by) continue
    if ((meta as { dismissed?: boolean }).dismissed) continue
    // A selfmod card someone already approved is in the engine's hands now.
    if (type === 'selfmod' && (meta as { approved_by?: string }).approved_by) continue
    // Received-mail display cards carry a real sender — nothing to send.
    if (type === 'email' && meta.from) continue
    const id = String(m.draft_id)
    if (seen.has(id)) continue
    seen.add(id)
    const { label, verb } = describe(meta)
    const keywords = [
      ...asList(meta.to), ...asList(meta.to).map(personName), meta.subject, meta.title,
      meta.branch, meta.channel, type, label,
    ].filter(Boolean).join(' ').toLowerCase()
    out.push({ draftId: id, type, label, verb, screenOnly: SCREEN_TYPES.has(type), keywords })
  }
  return out
}

export type CardCommand =
  | { kind: 'list' }
  /** Act on a card. `ordinal` is 1-based into the last list read out;
   *  `hint` is the free words that name it ("robin", "the agreement email"). */
  | { kind: 'act'; approve: boolean; ordinal?: number; hint?: string }

const LIST_CMD =
  /^(?:(?:ok(?:ay)?|so),?\s+)?(?:what(?:'s| is) (?:waiting|pending|open)(?: (?:on|for) me)?|what(?:'s| is) still open|what (?:needs|do i need to) (?:my )?(?:approv\w*|approve|sign off on|act on)|what cards are (?:open|waiting|pending)|(?:list|read|read me|show) (?:the |my )?(?:open |pending )?cards|any (?:open|pending) cards)\??\s*[.!?]*$/i

const NUM_WORDS: Record<string, number> = {
  one: 1, first: 1, two: 2, second: 2, three: 3, third: 3, four: 4, fourth: 4,
  five: 5, fifth: 5, six: 6, sixth: 6, seven: 7, seventh: 7, eight: 8, eighth: 8,
  nine: 9, ninth: 9, ten: 10, tenth: 10,
}

/** A card-naming phrase: "the email", "that draft", "the Robin email",
 *  "number two", "the second one", "the card". Must END in a card noun or be
 *  an ordinal, so "send Shiloh a note about the deck" is never a card command. */
const CARD_NOUN = '(?:email|e-mail|mail|draft|card|message|reply|invite|invitation|post|text|one)'

/** What speech-to-text actually writes down for "approve and ship" (an
 *  iPhone heard "A proven ship." and nothing was approved). */
const APPROVE_SOUNDALIKE =
  '(?:a ?proven|approved?|a ?prove|improve[ds]?|approve[ds]?) ?(?:and|in|an|n|&)? ?ship(?:ped)?(?: it)?'

const APPROVE_CMD = new RegExp(
  `^(?:(?:ok(?:ay)?|alright|yes|yeah),?\\s+)?(?:please\\s+)?(?:approve(?: and ship)?(?: it| that| this)?(?: and ship(?: it)?)?|ship it|${APPROVE_SOUNDALIKE}|approve (?:the |that |this )?(?:approval |selfmod )?card|go ahead and (?:approve|ship)(?: it)?)(?:\\s+(?:please|now))?\\s*[.!?]*$`,
  'i',
)
const ORDINAL = '(?:number\\s+)?(\\d+|one|two|three|four|five|six|seven|eight|nine|ten|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)(?:\\s+one)?'
const ACT_ORDINAL = new RegExp(
  `^(?:(?:ok(?:ay)?|alright),?\\s+)?(send|approve|ship|publish)\\s+(?:the\\s+)?${ORDINAL}\\s*[.!?]*$`, 'i',
)
const ACT_NAMED = new RegExp(
  `^(?:(?:ok(?:ay)?|alright),?\\s+)?(?:(?:go ahead and|please)\\s+)?(send|approve|publish)\\s+(?:the|that|this|my)\\s+(.{0,60}?\\b${CARD_NOUN})(?:\\s+(?:now|please))?\\s*[.!?]*$`,
  'i',
)

function toNum(s: string): number | undefined {
  const n = Number(s)
  if (Number.isInteger(n) && n > 0) return n
  return NUM_WORDS[s.toLowerCase()]
}

/** A whole utterance that is about a card, or null. A bare "send it" is NOT
 *  matched here — that is the composer's send word; the provider only turns it
 *  into a card send when there's nothing in the buffer to send. */
export function parseCardCommand(raw: string): CardCommand | null {
  const text = (raw || '').trim()
  if (!text) return null
  if (LIST_CMD.test(text)) return { kind: 'list' }
  if (APPROVE_CMD.test(text)) return { kind: 'act', approve: true }
  const o = text.match(ACT_ORDINAL)
  if (o) {
    const n = toNum(o[2])
    if (n) return { kind: 'act', approve: /approve|ship/i.test(o[1]), ordinal: n }
  }
  const named = text.match(ACT_NAMED)
  if (named) {
    const phrase = named[2].trim()
    const ord = phrase.match(new RegExp(`^${ORDINAL}$`, 'i'))
    if (ord) {
      const n = toNum(ord[1])
      if (n) return { kind: 'act', approve: /approve/i.test(named[1]), ordinal: n }
    }
    return { kind: 'act', approve: /approve/i.test(named[1]), hint: phrase }
  }
  return null
}

const STOP_WORDS = new Set([
  'the', 'that', 'this', 'my', 'to', 'for', 'about', 'a', 'an', 'one', 'draft', 'card',
  'email', 'e-mail', 'mail', 'message', 'reply', 'invite', 'invitation', 'post', 'text',
])

export type Resolution =
  | { kind: 'one'; card: VoiceCard }
  | { kind: 'many'; cards: VoiceCard[] }
  | { kind: 'none' }

/** Which card the owner means. Ordinals index the list last read out (falling
 *  back to the open cards in order); a hint keeps the cards whose recipients,
 *  subject or title mention every content word; with neither, "approve" picks
 *  approval cards and "send" everything else. One match → that card; several
 *  → the caller asks; the newest is never silently picked over another. */
export function resolveCard(
  cards: VoiceCard[],
  cmd: { approve: boolean; ordinal?: number; hint?: string },
  lastListed?: VoiceCard[] | null,
): Resolution {
  if (cmd.ordinal) {
    const list = lastListed && lastListed.length ? lastListed : cards
    const c = list[cmd.ordinal - 1]
    // The listed card may have been sent since; only act on one still open.
    if (c && cards.some(x => x.draftId === c.draftId)) return { kind: 'one', card: c }
    return { kind: 'none' }
  }
  let pool = cards.filter(c => (cmd.approve ? c.type === 'selfmod' : c.type !== 'selfmod'))
  if (cmd.hint) {
    const hint = cmd.hint.toLowerCase()
    const words = hint.split(/[^a-z0-9@.]+/).filter(w => w && !STOP_WORDS.has(w))
    if (words.length) {
      const all = cards.filter(c => words.every(w => c.keywords.includes(w)))
      pool = all.length ? all : []
    } else if (/\b(?:e-?mail|mail)\b/.test(hint)) {
      pool = pool.filter(c => c.type === 'email')
    } else if (/\binvite|invitation\b/.test(hint)) {
      pool = pool.filter(c => c.type === 'calendar' || c.type === 'event')
    }
  }
  if (pool.length === 1) return { kind: 'one', card: pool[0] }
  if (pool.length > 1) return { kind: 'many', cards: pool }
  return { kind: 'none' }
}

export type Confirm = 'yes' | 'no' | null

const YES =
  /^(?:yes|yeah|yep|yup|sure|confirm(?:ed)?|do it|go ahead|go for it|send it|ship it|approve(?: it)?|correct|that's right|yes please|yes,? (?:send|ship|approve|confirm|do it|go ahead)(?: it)?(?: please)?)\s*[.!?]*$/i
const NO =
  /^(?:no|nope|nah|cancel|cancel that|don't|do not|don't send(?: it)?|wait|hold on|hold off|not yet|never ?mind|stop)\s*[.!?]*$/i

/** The answer to "Send X? Say yes to confirm." Anything that is not a clear
 *  yes or no is null: the pending action is dropped, never assumed. */
export function parseConfirm(raw: string): Confirm {
  const t = (raw || '').trim().replace(/^(?:ok(?:ay)?|alright),?\s+/i, '')
  if (YES.test(t)) return 'yes'
  if (NO.test(t)) return 'no'
  return null
}

/** "1, the email to robin abel. 2, the approval card, …" */
export function speakList(cards: VoiceCard[]): string {
  if (!cards.length) return 'Nothing in this thread is waiting on you.'
  const n = cards.length
  const head = n === 1 ? 'One card is waiting on you.' : `${n} cards are waiting on you.`
  const items = cards.map((c, i) => `${i + 1}: ${c.label}${c.screenOnly ? ', which needs the screen' : ''}.`)
  return [head, ...items, n === 1 ? 'Say "send it" or "approve it".' : 'Say, for example, "send number 1".'].join(' ')
}

export function confirmPrompt(c: VoiceCard): string {
  return `${c.verb} ${c.label}? Say yes to confirm.`
}

/* What a card offers by voice is no longer decided here: lib/cardControls
 * scans the card's real buttons and fields from the DOM, and lib/cardVoice
 * reads and matches them. This file keeps the thread-level
 * part: which cards are open, "what's waiting on me", ordinals, confirm. */

export function letters(s: string): string {
  return s.toLowerCase().replace(/[^a-z]/g, '')
}

export function similarity(a: string, b: string): number {
  if (!a || !b) return 0
  const d: number[] = Array.from({ length: b.length + 1 }, (_, j) => j)
  for (let i = 1; i <= a.length; i++) {
    let prev = d[0]
    d[0] = i
    for (let j = 1; j <= b.length; j++) {
      const tmp = d[j]
      d[j] = Math.min(d[j] + 1, d[j - 1] + 1, prev + (a[i - 1] === b[j - 1] ? 0 : 1))
      prev = tmp
    }
  }
  return 1 - d[b.length] / Math.max(a.length, b.length)
}

/** "A proven ship." and friends — what an iPhone writes for "approve and ship". */
export function isApproveSoundalike(raw: string): boolean {
  return APPROVE_CMD.test((raw || '').trim())
}

/* ------------------- "What's waiting on me EVERYWHERE" ------------------- *
 * The per-thread list above, across every thread the
 * requester OWNS (GET /api/voice/open-cards is owner-scoped server-side, and
 * the groups are filtered again here). Numbered per card; "go to number 2"
 * opens that card's thread — it never acts on the card from here. */

const EVERYWHERE_CMD =
  /^(?:(?:ok(?:ay)?|so),?\s+)?(?:what(?:'s| is) (?:waiting|pending|open)(?: (?:on|for) me)?|what (?:needs|do i need to) (?:my )?(?:approv\w*|approve|sign off on|act on)|what cards are (?:open|waiting|pending)|(?:list|read|read me|show) (?:the |my |all )?(?:open |pending )?cards|any (?:open|pending) cards)(?:,)?\s+(?:everywhere|anywhere|in all (?:my |of my |the )?(?:threads|tasks|chats)|across (?:all )?(?:my )?(?:threads|tasks))\??\s*[.!?]*$/i

/** "what's waiting on me everywhere" / "… in all threads" — whole utterance. */
export function isEverywhereList(raw: string): boolean {
  return EVERYWHERE_CMD.test((raw || '').trim())
}

export type ThreadCards = {
  task_number: number
  title: string
  cards: VoiceCard[]
  /** Set by the server/list for threads shared with the requester. */
  shared_with_me?: boolean
}

/** The spoken cross-thread list, plus the thread behind each number. */
export function speakListEverywhere(
  groups: ThreadCards[],
  max = 10,
): { speech: string; choices: number[] } {
  const owned = groups.filter(g => !g.shared_with_me && g.cards.length)
  const flat = owned.flatMap(g => g.cards.map(c => ({ g, c })))
  if (!flat.length) return { speech: 'Nothing in any of your threads is waiting on you.', choices: [] }
  const shown = flat.slice(0, max)
  const n = flat.length
  const threads = owned.length
  const head = n === 1
    ? 'One card is waiting on you.'
    : `${n} cards are waiting on you, in ${threads} thread${threads === 1 ? '' : 's'}.`
  const items = shown.map(({ g, c }, i) => {
    const title = (g.title || '').trim()
    return `Number ${i + 1}, task ${g.task_number}${title ? `, ${title}` : ''}: ${c.label}.`
  })
  const more = n > shown.length ? [`And ${n - shown.length} more.`] : []
  return {
    speech: [head, ...items, ...more, 'Say go to number 1 to open that thread.'].join(' '),
    choices: shown.map(({ g }) => g.task_number),
  }
}

/** Wilder iPhone spellings of "approve and ship" ("A
 *  proven ship.", "Ruben Shep."). Too loose to act on at thread level — a
 *  "Ruben ship" there might be about a person — so these only count while a
 *  card is in FOCUS and offers an Approve button (cardVoice matchControl),
 *  and like every approve they only ever lead to "…? Say yes to confirm". */
const FOCUSED_APPROVE_SOUNDALIKE = new RegExp(
  '^(?:(?:ok(?:ay)?|alright|yes|yeah),?\\s+)?(?:please\\s+)?'
  + '(?:a ?proven?|a ?proved?|a ?proves|approv(?:e[ds]?|ing)|improv(?:e[ds]?|ing)|proven?|prove[ds]?|a ?proof|a ?prude?nt|rub[ey]n|reuben|rueben|rubin|ruben|a ?ruben)'
  + '\\s*(?:and|in|an|n|&|on|end|un)?\\s*'
  + '(?:ship(?:ped|s)?|shep|sheep|chip|shop|shipping)(?: it)?'
  + '(?:\\s+(?:please|now))?\\s*[.!?]*$',
  'i',
)

/** isApproveSoundalike, plus the wilder spellings that are only safe when a
 *  card is already focused. */
export function isFocusedApproveSoundalike(raw: string): boolean {
  const t = (raw || '').trim()
  return isApproveSoundalike(t) || FOCUSED_APPROVE_SOUNDALIKE.test(t)
}

export const SKIP_OPT = /^(?:skip(?: it| that| this)?|next|not now|later|leave it|no|nope|pass)\s*[.!?]*$/i
