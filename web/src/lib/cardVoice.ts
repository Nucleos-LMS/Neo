/**
 * Hands-free voice over ANY card, screen-reader style.
 *
 * The card is announced by its label, then what `scanCard` found on it right
 * now — "Options: Discard, Schedule, Send. Fields: To, Subject, Email body."
 * — and your next words are matched against exactly those names. No table of
 * card types lives here: a card that grows a button grows a spoken option.
 *
 * Safety, unchanged in spirit from voiceCards: anything outward or
 * irreversible (send, approve, ship, publish, delete, schedule, buy… or any
 * button styled as the primary action) is read back and needs a spoken "yes"
 * (parseConfirm). Silence never confirms, and nothing on a timer ever presses
 * a control — auto-send only posts the composer buffer.
 *
 * The parsing is pure; `createCardVoice` holds the little bit of state (the
 * focused card, the pending confirm) so HandsFreeProvider only has to route
 * utterances into it.
 */
import {
  scanCard, findCardRoot, needsScreen, activate, setFieldValue, chooseOption,
  toggleCheckbox, popupSnapshot, newPopup, squash,
  type CardControl, type ControlOption,
} from './cardControls'
import { letters, similarity, isFocusedApproveSoundalike, parseConfirm, SKIP_OPT } from './voiceCards'
import { parseUtterance } from './voiceCommands'
import { voiceTrace } from './voiceRecorder'
import {
  ackTexts, classifyOutcome, failureText, successCounts, SKIPPED_ACK, CANCELLED_ACK,
  type CardSnap,
} from './voiceAck'

/* ------------------------------------------------------------------ */
/* Speech                                                              */
/* ------------------------------------------------------------------ */

/** "Schedule · Nov 20, 3:00 PM" is spoken whole, but answers to "schedule". */
function shortName(name: string): string {
  return squash(name.split(/\s[·•|—–(]\s?|:\s/)[0]) || name
}

function spokenName(name: string): string {
  return squash(name.replace(/&/g, 'and').replace(/…$/, ''))
}

const FIELD_KINDS = new Set(['text', 'select', 'choice', 'checkbox'])

export function buttonsOf(cs: CardControl[]): CardControl[] {
  return cs.filter(c => c.kind === 'button')
}
export function fieldsOf(cs: CardControl[]): CardControl[] {
  return cs.filter(c => FIELD_KINDS.has(c.kind))
}

/** The things an ordinal ("number 2") points at, in the order they were read:
 *  a bare picker (an autocomplete list, a menu) reads its options numbered;
 *  anything else reads its buttons. */
export function numberedChoices(cs: CardControl[]): { name: string; el: HTMLElement; ctl: CardControl; opt?: ControlOption }[] {
  const btns = buttonsOf(cs)
  const pickers = cs.filter(c => c.kind === 'choice')
  if (!btns.length && pickers.length === 1) {
    const p = pickers[0]
    return (p.options ?? []).map(o => ({ name: o.name, el: o.el, ctl: p, opt: o }))
  }
  return btns.map(b => ({ name: b.name, el: b.el, ctl: b }))
}

export type TailOpts = { screen?: boolean; taskNumber?: string | number | null }

/** What follows a card's label when it is read: its live options and fields,
 *  or that it needs the screen. Empty when the card has nothing to operate. */
export function optionsSpeech(cs: CardControl[], opts: TailOpts = {}): string {
  if (opts.screen) {
    return opts.taskNumber != null && opts.taskNumber !== ''
      ? `This one needs the screen. Open task ${opts.taskNumber}.`
      : 'This one needs the screen.'
  }
  const parts: string[] = []
  const btns = buttonsOf(cs)
  const pickers = cs.filter(c => c.kind === 'choice')
  if (!btns.length && pickers.length === 1 && (pickers[0].options ?? []).length) {
    const os = pickers[0].options!.slice(0, 6)
    parts.push(`Options: ${os.map((o, i) => `${i + 1}, ${spokenName(o.name)}`).join('. ')}.`)
  } else if (btns.length) {
    parts.push(`Options: ${btns.map(b => spokenName(b.name)).join(', ')}.`)
  }
  const fields = fieldsOf(cs).filter(f => !(f.kind === 'choice' && !btns.length && pickers.length === 1))
  if (fields.length) parts.push(`Fields: ${fields.map(f => spokenName(f.name)).join(', ')}.`)
  return parts.join(' ')
}

/* ------------------------------------------------------------------ */
/* Safety                                                              */
/* ------------------------------------------------------------------ */

const RISKY_WORDS =
  /\b(?:send|sending|approve|approved|ship|publish|post|delete|discard|schedule|book|buy|purchase|pay|order|check ?out|checkout|confirm|submit|reply|forward|share|invite|accept|decline|unsubscribe|archive|revoke|disconnect|sign|transfer)\b/i

/** Outward or irreversible → needs a spoken yes. Named by its words OR styled
 *  as the card's primary action (whatever a future card calls its main button). */
export function isRisky(ctl: Pick<CardControl, 'kind' | 'name' | 'primary'>): boolean {
  if (ctl.kind !== 'button') return false
  return Boolean(ctl.primary) || RISKY_WORDS.test(ctl.name)
}

export function confirmText(name: string, label: string): string {
  return `${spokenName(shortName(name))} ${label}? Say yes to confirm.`.replace(/\s+/g, ' ')
}

/* ------------------------------------------------------------------ */
/* Matching                                                            */
/* ------------------------------------------------------------------ */

const NUM: Record<string, number> = {
  one: 1, first: 1, two: 2, second: 2, to: 2, too: 2, three: 3, third: 3, four: 4, for: 4,
  fourth: 4, five: 5, fifth: 5, six: 6, sixth: 6,
}
const ORDINAL_RE =
  /^(?:(?:number|option|choice|pick|the)\s+)?(\d|one|first|two|second|three|third|four|fourth|five|fifth|six|sixth)(?:\s+one)?$/i

const FILLER =
  /\b(?:ok(?:ay)?|alright|um+|uh+|please|now|it|that|this|the card|hit|press|tap|click|choose|pick|select|go with|do|let's|lets|i'll|i will|i want(?: to)?)\b/gi

export type ControlPick =
  | { kind: 'skip' }
  | { kind: 'button'; ctl: CardControl }
  | { kind: 'option'; ctl: CardControl; opt: ControlOption }

/** Which of the controls just read out was said. Matched on SOUND
 *  (Levenshtein over letters, ≥ 0.7) so "a proven ship" hits "Approve &
 *  ship"; a short utterance only — a real sentence is a message, not a pick. */
export function matchControl(raw: string, cs: CardControl[]): ControlPick | null {
  const text = squash(raw).replace(/^(?:ok(?:ay)?|alright|yeah|um|uh),?\s+/i, '').replace(/[.!?,]+$/g, '')
  if (!text) return null
  if (SKIP_OPT.test(text)) {
    // …unless the card really has a button by that name ("No thanks" is not "no").
    return { kind: 'skip' }
  }
  if (text.split(/\s+/).length > 6) return null

  const ord = text.match(ORDINAL_RE)
  if (ord) {
    const n = Number(ord[1]) || NUM[ord[1].toLowerCase()]
    const list = numberedChoices(cs)
    const hit = n ? list[n - 1] : undefined
    if (hit) return hit.opt ? { kind: 'option', ctl: hit.ctl, opt: hit.opt } : { kind: 'button', ctl: hit.ctl }
  }

  const said = letters(text.replace(FILLER, ' '))
  if (!said) return null
  let best: { score: number; pick: ControlPick } | null = null
  const consider = (names: string[], pick: ControlPick) => {
    for (const n of names) {
      const s = Math.max(similarity(said, letters(n)), similarity(said, letters(shortName(n))))
      if (!best || s > best.score) best = { score: s, pick }
    }
  }
  for (const c of cs) {
    if (c.kind === 'button') consider([c.name, spokenName(c.name)], { kind: 'button', ctl: c })
    else if ((c.kind === 'choice' || c.kind === 'select') && c.options) {
      for (const o of c.options) consider([o.name], { kind: 'option', ctl: c, opt: o })
    }
  }
  const b = best as { score: number; pick: ControlPick } | null
  if (b && b.score >= 0.7) return b.pick
  // The iPhone's spelling of "approve and ship" is too far from it for edit
  // distance alone ("A proven ship."), so the known sound-alikes map too.
  if (isFocusedApproveSoundalike(raw)) {
    const ap = cs.find(c => c.kind === 'button' && /approve/i.test(c.name))
    if (ap) return { kind: 'button', ctl: ap }
  }
  return null
}

export type FieldEdit = { field: string; value: string; mode: 'replace' | 'append' }

/** "set the subject to X", "change to to robin", "subject: X",
 *  "add Shiloh to cc", "add a line to the body saying X". */
export function parseFieldEdit(raw: string): FieldEdit | null {
  const text = squash(raw)
  let m = text.match(/^(?:please\s+)?(?:set|change|make|update|put)\s+(?:the\s+)?(.{1,30}?)\s+(?:field\s+)?(?:to|as|=)\s+([\s\S]+)$/i)
  if (m) return { field: m[1], value: m[2], mode: 'replace' }
  m = text.match(/^(?:please\s+)?(?:add|append)\s+([\s\S]+?)\s+to\s+(?:the\s+)?(.{1,30}?)(?:\s+field)?[.!]?$/i)
  if (m) return { field: m[2], value: m[1], mode: 'append' }
  m = text.match(/^(?:the\s+)?([a-z][a-z ]{0,23}?)\s*:\s+([\s\S]+)$/i)
  if (m) return { field: m[1], value: m[2], mode: 'replace' }
  return null
}

/** The field a spoken name means: exact alias, every spoken word inside the
 *  name ("body" ⊂ "email body"), or close by sound. */
export function matchField(phrase: string, cs: CardControl[]): CardControl | null {
  const p = squash(phrase).toLowerCase().replace(/^the\s+/, '').replace(/\s+(?:field|line|box)$/, '')
  if (!p) return null
  const fields = cs.filter(c => FIELD_KINDS.has(c.kind))
  const exact = fields.find(f => f.aliases.includes(p) || f.name.toLowerCase() === p)
  if (exact) return exact
  const words = p.split(/\s+/)
  const contained = fields.find(f => [f.name.toLowerCase(), ...f.aliases]
    .some(a => words.every(w => a.split(/\s+/).includes(w))))
  if (contained) return contained
  let best: { s: number; f: CardControl } | null = null
  for (const f of fields) {
    for (const a of [f.name, ...f.aliases]) {
      const s = similarity(letters(p), letters(a))
      if (!best || s > best.s) best = { s, f }
    }
  }
  return best && best.s >= 0.75 ? best.f : null
}

/** A spoken value, tidied: ASR's trailing period is dropped for one-line
 *  fields ("Subject: Lunch." → "Lunch"), kept in a body. */
export function cleanValue(v: string, multiline?: boolean): string {
  const t = v.trim()
  return multiline ? t : t.replace(/[.。]+$/, '').trim()
}

const FREEFORM =
  /^(?:please\s+|can you\s+|could you\s+)?(?:make|add|remove|drop|cut|change|rewrite|reword|redo|shorten|lengthen|tweak|fix|mention|include|say|put|use|replace|update|edit|trim|tighten|soften|polish|expand|simplify|translate|sign)\b/i

/** "make it shorter", "add a line about pricing": an edit for the MODEL, not a
 *  control. Returned as the prefix that tells the reply which draft to update. */
export function freeformPrefix(raw: string, card: { id: string; label: string }): string | null {
  const t = squash(raw)
  if (t.split(/\s+/).length < 2 || !FREEFORM.test(t)) return null
  return `[About the card ${card.id} (${card.label}) — update that draft:] `
}

/** The read-aloud text for an open card: its label, then its live tail. */
export function withCardTail(text: string, tail: string): string {
  return tail ? `${text.trim()} ${tail}` : text
}

/** Should this utterance be offered to the focused card at all?
 *  - an answer to a pending "Say yes to confirm" always is;
 *  - a session command spoken ALONE ("stop", "end", "repeat that", "scratch
 *    that") never is — "end" must not sound-match a Send button;
 *  - nor is anything said while a message is being composed: a "send" then
 *    sends the buffer, it never presses a card. */
export function routeToCard(text: string, buffer: string, pendingConfirm: boolean): boolean {
  if (pendingConfirm) return true
  const u = parseUtterance(text)
  if (u && (u.kind === 'stop' || u.kind === 'clear' || u.kind === 'repeat' || u.kind === 'nextPara' || u.kind === 'prevPara' || u.kind === 'pause')) return false
  if (buffer.trim()) return false
  return true
}

/* ------------------------------------------------------------------ */
/* The controller                                                      */
/* ------------------------------------------------------------------ */

/** What a card looks like right now, for `classifyOutcome` (lib/voiceAck). */
export function snapshotCard(root: Element | null, ctl: Pick<CardControl, 'el'>): CardSnap {
  if (!root || !root.isConnected) {
    return { present: false, controlLive: false, busy: false, errors: [], successes: {} }
  }
  const el = ctl.el as HTMLButtonElement
  const controlLive = el.isConnected && root.contains(el) && !el.disabled && el.getAttribute('aria-disabled') !== 'true'
  const busy = Boolean(root.querySelector('.animate-spin, [aria-busy="true"]'))
    || Array.from(root.querySelectorAll('button')).some(b =>
      (b.disabled || b.getAttribute('aria-disabled') === 'true') && /(?:…|\.\.\.)$/.test(squash(b.textContent)))
  const errors = Array.from(root.querySelectorAll('[role="alert"], .text-red, [data-voice-error]'))
    .map(e => squash(e.getAttribute('data-voice-error') || e.getAttribute('title') || e.textContent))
    .filter(Boolean)
  const st = root.querySelector('[data-voice-status]')
  return {
    present: true,
    controlLive,
    busy,
    errors,
    successes: successCounts(root.textContent || ''),
    status: st ? st.getAttribute('data-voice-status') : null,
    statusReason: st ? st.getAttribute('data-voice-reason') : null,
  }
}

export type CardVoiceDeps = {
  say: (text: string) => void
  /** How an acknowledgment is spoken. `now` = the in-progress ack right after
   *  the yes; `later` = the outcome, which must wait for the floor (the
   *  person may be talking by then). Defaults to `say`. */
  ack?: (text: string, when: 'now' | 'later') => void
  doc?: Document
  now?: () => number
  wait?: (ms: number) => Promise<void>
}

export type Handled =
  | { consumed: true }
  | { consumed: false; prefix?: string }

type Focus = { id: string; label: string; root: () => Element | null; expires: number }
type Pending = { ctl: CardControl; label: string; expires: number; root: () => Element | null }

export const FOCUS_MS = 60_000
export const POPUP_SETTLE_MS = 300
export const SUGGEST_SETTLE_MS = 700
/** Outcome watch after a confirmed press: poll this often, give up after
 *  WATCH_MS unless the card said it ACCEPTED (then a promotion may take
 *  minutes, up to WATCH_ACCEPTED_MS, and the result is still spoken). */
export const WATCH_POLL_MS = 250
export const WATCH_MS = 30_000
export const WATCH_ACCEPTED_MS = 15 * 60_000
/** The card never showed an outcome: say so rather than guess. */
export const NO_ANSWER_ACK = 'No answer yet. Check the card.'

/** Card label from the root itself when the caller has none. */
export function rootLabel(root: Element): string {
  const named = root.querySelector('[aria-label]')
  const own = root.getAttribute('aria-label') || named?.getAttribute('aria-label') || ''
  return squash(own) ? `the ${squash(own).toLowerCase()}` : 'this card'
}

export function createCardVoice(deps: CardVoiceDeps) {
  const doc = () => deps.doc ?? document
  const now = () => (deps.now ? deps.now() : Date.now())
  const wait = deps.wait ?? ((ms: number) => new Promise<void>(r => setTimeout(r, ms)))
  let focus: Focus | null = null
  let pending: Pending | null = null
  // Bumped by reset(): a watcher from a finished session never speaks.
  let watchGen = 0
  const ack = (text: string, when: 'now' | 'later') => (deps.ack ? deps.ack(text, when) : deps.say(text))

  function liveRoot(id: string): () => Element | null {
    return () => findCardRoot(id, doc())
  }

  /** The tail to append when card `id` is read: live options, or "needs the
   *  screen". '' when it isn't in the DOM (nothing to say → nothing claimed). */
  function tail(id: string): string {
    const root = findCardRoot(id, doc())
    if (!root) return ''
    const cs = scanCard(root)
    const screen = needsScreen(root, cs)
    return optionsSpeech(cs, { screen, taskNumber: root.getAttribute('data-voice-task') })
  }

  function focusCard(id: string, label?: string) {
    const root = findCardRoot(id, doc())
    focus = { id, label: label || (root ? rootLabel(root) : 'this card'), root: liveRoot(id), expires: now() + FOCUS_MS }
    voiceTrace('card_focus', { draft: id, label: focus.label, inDom: !!root, controls: root ? scanCard(root).map(c => `${c.kind}:${c.name}`).slice(0, 20) : [] })
  }

  function blur() { focus = null }
  function reset() { focus = null; pending = null; watchGen++ }

  /** Press a control, then follow it: a dialog / menu / listbox that the press
   *  opened is scanned and read the same way (Schedule → its time picker).
   *  A CONFIRMED press (`root` given) is acknowledged out loud — "Shipping."
   *  now — and then watched on the card until it shows how it went
   *  ("Shipped." / "That didn't go through: …"). Never claimed early. */
  function press(ctl: CardControl, root?: () => Element | null) {
    if (!ctl.el.isConnected || (ctl.el as HTMLButtonElement).disabled) {
      voiceTrace('card_press_refused', { control: ctl.name, kind: ctl.kind, connected: ctl.el.isConnected, disabled: !!(ctl.el as HTMLButtonElement).disabled })
      deps.say('That card changed. Nothing was pressed.')
      return
    }
    const before = popupSnapshot(doc())
    const texts = root ? ackTexts(ctl.name) : null
    const snap0 = root ? snapshotCard(root(), ctl) : null
    if (texts) ack(texts.start, 'now')
    voiceTrace('card_press', { draft: focus?.id ?? null, control: ctl.name, kind: ctl.kind, confirmed: !!root, tag: ctl.el.tagName.toLowerCase(), testid: ctl.el.getAttribute('data-testid') })
    try {
      activate(ctl.el)
    } catch (e) {
      voiceTrace('card_press_threw', { control: ctl.name, error: String((e as Error)?.message ?? e).slice(0, 300) })
      throw e
    }
    const gen = watchGen
    void wait(POPUP_SETTLE_MS).then(() => {
      if (gen !== watchGen) return
      const pop = newPopup(before, ctl.el, doc())
      voiceTrace('card_press_settled', { control: ctl.name, popup: pop ? (pop.getAttribute('aria-label') || pop.getAttribute('role') || pop.tagName.toLowerCase()) : null, watching: !!(root && texts && snap0) })
      if (pop && followPopup(pop, spokenName(shortName(ctl.name)))) return
      if (root && texts && snap0) {
        void watch(ctl, root, texts, snap0, gen)
        return
      }
      deps.say(`${spokenName(shortName(ctl.name))}: done.`)
    })
  }

  async function watch(
    ctl: CardControl, root: () => Element | null,
    texts: ReturnType<typeof ackTexts>, snap0: CardSnap, gen: number,
  ) {
    const started = now()
    let accepted = false
    let last = snap0
    // Bounded by polls as well as the clock, so a stopped clock can't spin.
    let waited = 0
    for (;;) {
      if (gen !== watchGen) return
      const snap = snapshotCard(root(), ctl)
      const out = classifyOutcome(last, snap)
      if (out.kind !== 'pending') voiceTrace('card_outcome', { control: ctl.name, ...out, afterMs: now() - started })
      if (out.kind === 'failed') { ack(failureText(out.reason), 'later'); return }
      if (out.kind === 'done') { ack(texts.done, 'later'); return }
      if (out.kind === 'gone') return
      if (out.kind === 'accepted' && !accepted) {
        accepted = true
        if (texts.accepted) ack(texts.accepted, 'later')
      }
      // Compare against the newest state once the card has moved, so the
      // status that said "accepted" is the baseline for the final verdict.
      if (out.kind === 'accepted') last = snap
      const limit = accepted ? WATCH_ACCEPTED_MS : WATCH_MS
      if (now() - started >= limit || waited >= limit) {
        voiceTrace('card_outcome', { control: ctl.name, kind: 'no_answer', accepted, afterMs: now() - started })
        if (!accepted) ack(NO_ANSWER_ACK, 'later')
        return
      }
      const step = accepted ? WATCH_POLL_MS * 4 : WATCH_POLL_MS
      waited += step
      await wait(step)
    }
  }

  function followPopup(pop: HTMLElement, from: string): boolean {
    const cs = scanCard(pop)
    if (!cs.length) return false
    const name = squash(pop.getAttribute('aria-label')) || from
    focus = { id: focus?.id ?? '', label: name, root: () => (pop.isConnected ? pop : null), expires: now() + FOCUS_MS }
    deps.say(`${name}. ${optionsSpeech(cs, { screen: needsScreen(pop, cs) })}`.trim())
    return true
  }

  function setField(ctl: CardControl, edit: FieldEdit) {
    if (ctl.kind === 'select' || ctl.kind === 'choice') {
      const want = cleanValue(edit.value)
      const opt = (ctl.options ?? [])
        .map(o => ({ o, s: Math.max(similarity(letters(want), letters(o.name)), letters(o.name).includes(letters(want)) && letters(want).length >= 3 ? 0.8 : 0) }))
        .sort((a, b) => b.s - a.s)[0]
      if (!opt || opt.s < 0.6) {
        deps.say(`I didn't find ${want} in ${spokenName(ctl.name)}. ${optionsSpeech([ctl])}`)
        return
      }
      chooseOption(ctl, opt.o)
      deps.say(`${spokenName(ctl.name)} set to ${spokenName(opt.o.name)}.`)
      return
    }
    if (ctl.kind === 'checkbox') {
      const on = !/^(?:off|no|false|unchecked|disabled?)$/i.test(cleanValue(edit.value))
      toggleCheckbox(ctl, on)
      deps.say(`${spokenName(ctl.name)} ${on ? 'on' : 'off'}.`)
      return
    }
    const value = cleanValue(edit.value, ctl.multiline)
    const autocomplete = ctl.el.getAttribute('role') === 'combobox' || ctl.el.getAttribute('aria-autocomplete') === 'list'
    const before = popupSnapshot(doc())
    if (!setFieldValue(ctl, value, edit.mode)) {
      deps.say(`I can't fill ${spokenName(ctl.name)} by voice.`)
      return
    }
    if (!autocomplete) {
      deps.say(edit.mode === 'append'
        ? `Added to ${spokenName(ctl.name)}.`
        : `${spokenName(ctl.name)} set to ${ctl.multiline && value.length > 80 ? 'what you said' : value}.`)
      return
    }
    // A recipient pill input: let the card's own autocomplete run and read
    // what it suggests; a full address commits on Enter like typing would.
    if (/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value)) {
      ctl.el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
      deps.say(`Added ${value} to ${spokenName(ctl.name)}.`)
      return
    }
    void wait(SUGGEST_SETTLE_MS).then(() => {
      const pop = newPopup(before, ctl.el, doc())
      if (pop && followPopup(pop, `Suggestions for ${spokenName(ctl.name)}`)) return
      deps.say(`Typed ${value} in ${spokenName(ctl.name)}. No suggestions came up.`)
    })
  }

  /** Route one utterance. `consumed` = it was about the card; otherwise the
   *  caller treats it as usual, with `prefix` set when it was a free-form edit
   *  of the focused card (the model gets told which draft). */
  function handle(raw: string): Handled {
    const text = squash(raw)
    if (!text) return { consumed: false }

    if (pending) {
      const p = pending
      pending = null
      const ans = now() < p.expires ? parseConfirm(text) : null
      voiceTrace('card_confirm_answer', { control: p.ctl.name, ans, expired: now() >= p.expires, text: text.slice(0, 200) })
      if (ans === 'yes') {
        press(p.ctl, p.root)
        return { consumed: true }
      }
      if (ans === 'no') {
        ack(CANCELLED_ACK, 'now')
        return { consumed: true }
      }
      // Anything else drops the pending press and is handled as usual.
    }

    if (!focus || now() >= focus.expires) return { consumed: false }
    const root = focus.root()
    if (!root) return { consumed: false }
    const cs = scanCard(root)

    if (needsScreen(root, cs)) {
      if (SKIP_OPT.test(text)) { focus = null; ack(SKIPPED_ACK, 'now'); return { consumed: true } }
      return { consumed: false }
    }

    const edit = parseFieldEdit(text)
    if (edit) {
      const f = matchField(edit.field, cs)
      if (f) {
        focus.expires = now() + FOCUS_MS
        setField(f, edit)
        return { consumed: true }
      }
    }

    const pick = matchControl(text, cs)
    if (pick) {
      const label = focus.label
      if (pick.kind === 'skip') {
        // A button literally named like the skip word wins over skipping.
        const named = buttonsOf(cs).find(b => letters(b.name) === letters(text))
        if (!named) { focus = null; ack(SKIPPED_ACK, 'now'); return { consumed: true } }
        return handleButton(named, label)
      }
      if (pick.kind === 'option') {
        focus.expires = now() + FOCUS_MS
        chooseOption(pick.ctl, pick.opt)
        deps.say(`${spokenName(pick.opt.name)} selected.`)
        return { consumed: true }
      }
      return handleButton(pick.ctl, label)
    }

    const prefix = freeformPrefix(text, { id: focus.id, label: focus.label })
    if (prefix) return { consumed: false, prefix }
    return { consumed: false }
  }

  function handleButton(ctl: CardControl, label: string): Handled {
    if (isRisky(ctl)) {
      voiceTrace('card_confirm_ask', { draft: focus?.id ?? null, control: ctl.name, label })
      const fid = focus?.id
      pending = { ctl, label, expires: now() + FOCUS_MS, root: focus?.root ?? (fid ? liveRoot(fid) : () => null) }
      deps.say(confirmText(ctl.name, label))
      return { consumed: true }
    }
    if (focus) focus.expires = now() + FOCUS_MS
    press(ctl)
    return { consumed: true }
  }

  /** "send number 2" / "approve it" resolved to card `id`: if the verb names
   *  one of its buttons, go straight to that button's confirm; otherwise read
   *  the card's options and listen. False when the card isn't on screen. */
  function actOn(id: string, label: string, verb?: string): boolean {
    const root = findCardRoot(id, doc())
    voiceTrace('card_act_on', { draft: id, label, verb: verb ?? null, inDom: !!root })
    if (!root) return false
    const cs = scanCard(root)
    focusCard(id, label)
    if (needsScreen(root, cs)) {
      deps.say(`${label}. ${optionsSpeech(cs, { screen: true, taskNumber: root.getAttribute('data-voice-task') })}`)
      return true
    }
    if (verb) {
      const pick = matchControl(verb, cs)
      if (pick && pick.kind === 'button') {
        handleButton(pick.ctl, label)
        return true
      }
    }
    const opts = optionsSpeech(cs)
    deps.say(opts ? `${label}. ${opts}` : `${label} has nothing I can press.`)
    return true
  }

  return {
    tail, focusCard, blur, reset, handle, actOn,
    /** Speak an acknowledgment through the same now/later (floor) routing. */
    ack,
    /** Test/diagnostic view of the state. */
    get state() { return { focus: focus ? { id: focus.id, label: focus.label } : null, pending: pending ? pending.ctl.name : null } },
  }
}

export type CardVoice = ReturnType<typeof createCardVoice>
