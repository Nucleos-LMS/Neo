/**
 * Moving between threads BY VOICE in hands-free: "go to
 * task 3741", "open the iOS app thread", "number 2", "go back".
 *
 * Same rule as every other hands-free command (lib/voiceCommands): a command
 * only counts when it is the WHOLE utterance. "I went to task 5 yesterday" is
 * a sentence for Neo, not a navigation.
 *
 * Topic matching only ever looks at threads the requester OWNS — a thread
 * someone shared with you is theirs, and "go to the budget thread" must never
 * land you in another person's budget thread because it fuzzily matched.
 *
 * Pure functions only, so the rules are testable without audio or a router.
 */
import type { TaskSummary } from './api'

export type NavCommand =
  /** `hedged`: the number came with "or whatever" / "I think" / "something
   *  like" — a guess, not an address (resolved by hedgedCandidates). */
  | { kind: 'goto'; task: number; hedged?: boolean }
  | { kind: 'topic'; topic: string }
  | { kind: 'back' }
  /** Pick from the numbered list Neo just read ("number 2"). 1-based. */
  | { kind: 'pick'; n: number }

const LEAD = '(?:(?:ok(?:ay)?|alright|so|echo|hey echo),?\\s+)?(?:please\\s+)?'
const GO = '(?:go(?: back)? to|open(?: up)?|switch(?: over)? to|jump to|take me to|bring up|pull up)'
const TAIL = '(?:\\s+(?:please|now))?\\s*[.!?]*$'

// "task 3741", "task number 3741", "task #3741", and what speech-to-text does
// to a four-digit number: "task 37 41", "task 3,741".
const GOTO_NUM = new RegExp(
  `^${LEAD}${GO}\\s+(?:task|thread)\\s+(?:number\\s+)?#?\\s*(\\d(?:[\\d,]|\\s(?=\\d))*)${TAIL}`, 'i',
)
// "go to the iOS app thread", "open my budget task".
const GOTO_TOPIC = new RegExp(
  `^${LEAD}${GO}\\s+(?:the|my)\\s+(.{1,60}?)\\s+(?:thread|task|conversation|chat)${TAIL}`, 'i',
)
const BACK = new RegExp(
  `^${LEAD}(?:go back|switch back|take me back|back to the (?:last|previous) (?:thread|task)|go (?:back )?to the (?:last|previous) (?:thread|task))${TAIL}`,
  'i',
)
const NUM_WORDS: Record<string, number> = {
  one: 1, first: 1, two: 2, second: 2, three: 3, third: 3, four: 4, fourth: 4,
  five: 5, fifth: 5, six: 6, sixth: 6, seven: 7, seventh: 7, eight: 8, eighth: 8,
  nine: 9, ninth: 9, ten: 10, tenth: 10,
}
const ORD = '(\\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)'
// "number 2", "go to number 2", "the second one". A bare "two" is not a pick:
// too easy to say as the start of something else.
const PICK = new RegExp(
  `^${LEAD}(?:${GO}\\s+)?(?:number\\s+${ORD}|the\\s+${ORD}\\s+one)${TAIL}`, 'i',
)

// ---- the looser goto ------------------------------------
// Real utterances the strict form missed: "Go to task two two nine four or
// whatever. Was." and "can you jump over to task 3740". A clear go-verb, then
// "task|thread <number>", in a SHORT utterance, is a jump. What still is NOT:
// anything before the verb that isn't a polite lead ("we should switch to
// task 9"), or a tail that carries on as an instruction ("…and tell them").

/** Spoken numbers → digits, only right after "task"/"thread"/"number". */
const UNITS: Record<string, number> = {
  zero: 0, oh: 0, o: 0, one: 1, two: 2, to: 2, too: 2, three: 3, four: 4, for: 4, five: 5,
  six: 6, seven: 7, eight: 8, ate: 8, nine: 9,
}
const TEENS: Record<string, number> = {
  ten: 10, eleven: 11, twelve: 12, thirteen: 13, fourteen: 14, fifteen: 15,
  sixteen: 16, seventeen: 17, eighteen: 18, nineteen: 19,
}
const TENS: Record<string, number> = {
  twenty: 20, thirty: 30, forty: 40, fourty: 40, fifty: 50, sixty: 60, seventy: 70, eighty: 80, ninety: 90,
}
// Homophones ("to", "for", "oh") count only INSIDE a run that began with a
// real number word, or they would eat "go to task five to …".
const NUM_START = `(?:\\d+|${[...Object.keys(TEENS), ...Object.keys(TENS), 'zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'hundred', 'thousand'].join('|')})`
const NUM_ANY = `(?:${NUM_START}|oh|hundred|thousand)`
const SPOKEN_RUN = new RegExp(
  `\\b(task|thread|number)(\\s+number)?(\\s+#?)(${NUM_START}(?:[\\s-]+${NUM_ANY})*)\\b`, 'gi',
)

/** "two two nine four" → 2294, "twenty two ninety four" → 2294, "thirty
 *  seven forty" → 3740, "three thousand seven hundred forty one" → 3741. */
export function spokenNumber(raw: string): number | null {
  const toks = raw.toLowerCase().split(/[\s-]+/).filter(Boolean)
  if (!toks.length) return null
  if (toks.includes('hundred') || toks.includes('thousand')) {
    let total = 0
    let cur = 0
    for (const t of toks) {
      if (/^\d+$/.test(t)) cur += Number(t)
      else if (t in UNITS) cur += UNITS[t]
      else if (t in TEENS) cur += TEENS[t]
      else if (t in TENS) cur += TENS[t]
      else if (t === 'hundred') cur = (cur || 1) * 100
      else if (t === 'thousand') { total += (cur || 1) * 1000; cur = 0 }
      else return null
    }
    const n = total + cur
    return n > 0 ? n : null
  }
  // Digit-by-digit or pairs: each token is a group, groups concatenate.
  let out = ''
  for (let i = 0; i < toks.length; i++) {
    const t = toks[i]
    if (/^\d+$/.test(t)) out += t
    else if (t in TEENS) out += String(TEENS[t])
    else if (t in TENS) {
      const next = toks[i + 1]
      if (next && next in UNITS && UNITS[next] > 0 && !['to', 'too', 'for', 'ate', 'o'].includes(next)) {
        out += String(TENS[t] + UNITS[next])
        i++
      } else out += String(TENS[t])
    } else if (t in UNITS) out += String(UNITS[t])
    else return null
  }
  const n = Number(out)
  return out && Number.isInteger(n) && n > 0 ? n : null
}

/** Spoken numbers after task/thread/number rewritten as digits. */
export function normalizeSpokenNumbers(text: string): string {
  return text.replace(SPOKEN_RUN, (all, kw: string, num: string | undefined, sp: string, run: string) => {
    // Trailing homophones were never part of the number: "task five to Shiloh".
    const toks = run.split(/([\s-]+)/)
    while (toks.length > 1 && /^(?:to|too|for|oh|o|ate)$/i.test(toks[toks.length - 1])) toks.splice(-2, 2)
    const kept = toks.join('')
    const n = spokenNumber(kept)
    if (n == null) return all
    return `${kw}${num ?? ''}${sp}${n}${run.slice(kept.length)}`
  })
}

const LOOSE_LEAD = new RegExp(
  '^(?:(?:ok(?:ay)?|alright|all right|so|and|cool|great|nice|perfect|um+|uh+|hmm+|yeah|right|hey(?:\\s+(?:neo|echo))?|neo|echo)[,.!]?\\s+)*'
  + '(?:(?:(?:can|could|would|will) you(?: please)?|let\'?s|lets|i (?:want|need|would like|\'d like) to|i wanna|please|just)\\s+)*',
  'i',
)
const LOOSE_GO = '(?:go|jump|switch|head|hop|move|flip|take me|bring up|pull up|open(?: up)?)(?:\\s+(?:back|over|on|across))?(?:\\s+(?:to|into))?(?:\\s+(?:the|my))?'
const LOOSE_GOTO = new RegExp(
  `^${LOOSE_GO}\\s+(?:task|thread)\\s+(?:number\\s+)?#?\\s*(\\d(?:[\\d,]|\\s(?=\\d))*)(.*)$`, 'i',
)
const FILLER = /\b(?:or whatever|or something|or so|or anything|please|now|thanks|thank you|right now|real quick|quickly)\b/gi
/** A tail word that means the sentence goes on as an instruction. */
const CONTINUES = new Set([
  'and', 'then', 'to', 'so', 'but', 'tell', 'send', 'say', 'ask', 'with', 'for', 'about', 'when', 'if',
  'because', 'after', 'before', 'and', 'write', 'reply', 'email', 'text', 'add', 'make', 'check',
])
/** Longer than this is a sentence, not a command. */
export const LOOSE_MAX_WORDS = 12

function looseGoto(text: string): number | null {
  if (text.split(/\s+/).filter(Boolean).length > LOOSE_MAX_WORDS) return null
  const norm = normalizeSpokenNumbers(text)
  const lead = norm.match(LOOSE_LEAD)
  const rest = norm.slice(lead ? lead[0].length : 0)
  const m = rest.match(LOOSE_GOTO)
  if (!m) return null
  const n = Number(m[1].replace(/[\s,]/g, ''))
  if (!Number.isInteger(n) || n <= 0) return null
  const tail = m[2].replace(FILLER, ' ').toLowerCase().split(/[^a-z0-9']+/).filter(Boolean)
  if (tail.length > 2 || tail.some(w => CONTINUES.has(w))) return null
  return n
}

/** Worth asking the fast lane about: a word that could mean "move". */
const NAV_CUE = /\b(?:jump|go|switch|open|take me|head|hop|pull up|back to|task|thread)\b/i
/** Longer than this is dictation; never hold it for the fast lane. */
export const CUE_MAX_WORDS = 30
export function hasNavCue(raw: string): boolean {
  const t = (raw || '').trim()
  if (!t || t.split(/\s+/).length > CUE_MAX_WORDS) return false
  return NAV_CUE.test(t)
}

/** Topics that are really "back" or "skip", never a thread name. */
const NOT_TOPICS = /^(?:next|last|previous|other|same|this|that|new)$/i

function toNum(s: string | undefined): number | undefined {
  if (!s) return undefined
  const n = Number(s)
  if (Number.isInteger(n) && n > 0) return n
  return NUM_WORDS[s.toLowerCase()]
}

/** A whole utterance that moves between threads, or null. */
export function parseNavCommand(raw: string): NavCommand | null {
  const text = (raw || '').trim()
  if (!text) return null
  if (BACK.test(text)) return { kind: 'back' }
  const num = text.match(GOTO_NUM)
  if (num) {
    const n = Number(num[1].replace(/[\s,]/g, ''))
    if (Number.isInteger(n) && n > 0) return { kind: 'goto', task: n }
  }
  const pick = text.match(PICK)
  if (pick) {
    const n = toNum(pick[1] ?? pick[2])
    if (n) return { kind: 'pick', n }
  }
  const loose = looseGoto(text)
  if (loose != null) return HEDGE.test(text) ? { kind: 'goto', task: loose, hedged: true } : { kind: 'goto', task: loose }
  const topic = text.match(GOTO_TOPIC)
  if (topic) {
    const t = topic[1].trim()
    // "go to the 3741 thread" is a number, said the long way.
    if (/^#?\d+$/.test(t)) return { kind: 'goto', task: Number(t.replace('#', '')) }
    if (!NOT_TOPICS.test(t)) return { kind: 'topic', topic: t }
  }
  return null
}

// ---- hedged numbers --------------------------------------------------------
// "Go to task two two nine four or whatever" may mean 2984, the thread the
// user just left; 2294, an older unrelated thread, must not be taken literally.
// A number said with a hedge is a GUESS: weigh it against where you just
// were and the threads whose numbers are a digit or two off.
export const HEDGE = /\b(?:or whatever|or something|or so|something like|somewhere around|around|about|roughly|i think|i guess|i believe|maybe|probably|i'?m not sure|not sure|whatever it is|or other|ish)\b/i

function digitDistance(a: string, b: string): number {
  const m = a.length
  const n = b.length
  let prev = Array.from({ length: n + 1 }, (_, j) => j)
  for (let i = 1; i <= m; i++) {
    const cur = [i]
    for (let j = 1; j <= n; j++) {
      const sub = prev[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1)
      // A swap of neighbours ("2948" for "2984") costs one, like a slip.
      const swap = i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1] ? prev[j - 2] + 1 : Infinity
      cur[j] = Math.min(prev[j] + 1, cur[j - 1] + 1, sub, swap)
    }
    prev = cur
  }
  return prev[n]
}

/** Is `b` a plausible mishearing / misremembering of `a`? Same length: up to
 *  two digits off. One digit longer or shorter: one slip. */
export function nearMiss(a: number, b: number): boolean {
  const x = String(a)
  const y = String(b)
  if (x === y) return false
  const d = digitDistance(x, y)
  return x.length === y.length ? d <= 2 : Math.abs(x.length - y.length) === 1 && d <= 1
}

/**
 * The threads a HEDGED number could mean, best first, at most 3:
 *  1. the thread you just came from, if its number is a near miss;
 *  2. the number as said, if it is one of your threads;
 *  3. your other threads with a near-miss number, most recent first
 *     (the task list order), closest digits first.
 * Never the thread you are in.
 */
export function hedgedCandidates(said: number, ctx: Pick<NavContext, 'current' | 'from' | 'tasks'>): number[] {
  const out: number[] = []
  const add = (n: number | null | undefined) => {
    if (n == null || n === ctx.current || out.includes(n) || out.length >= 3) return
    out.push(n)
  }
  if (ctx.from != null && nearMiss(said, ctx.from)) add(ctx.from)
  if (!ctx.tasks || ctx.tasks.some(t => t.task_number === said)) add(said)
  if (ctx.tasks) {
    const near = ctx.tasks
      .map((t, i) => ({ n: t.task_number, i, d: digitDistance(String(said), String(t.task_number)) }))
      .filter(x => nearMiss(said, x.n))
      .sort((a, b) => a.d - b.d || a.i - b.i)
    for (const x of near) add(x.n)
  }
  return out
}

/** Threads the requester owns — the only ones topic matching may land on. */
export function ownedTasks(tasks: TaskSummary[]): TaskSummary[] {
  return tasks.filter(t => !t.shared_with_me)
}

const TOPIC_STOP = new Set(['the', 'a', 'an', 'my', 'about', 'for', 'on', 'of', 'with', 'and', 'to'])

function words(s: string): string[] {
  return s.toLowerCase().split(/[^a-z0-9]+/).filter(w => w && !TOPIC_STOP.has(w))
}

function close(a: string, b: string): boolean {
  if (a === b) return true
  if (a.length >= 3 && b.startsWith(a)) return true
  if (b.length >= 3 && a.startsWith(b)) return true
  // One slip per ~5 letters: speech-to-text's "ios"→"io s" is handled by the
  // joined pass below; this catches "invoce" / "invoice".
  if (Math.min(a.length, b.length) < 4) return false
  let i = 0
  while (i < a.length && a[i] === b[i]) i++
  let j = 0
  while (j < a.length - i && j < b.length - i && a[a.length - 1 - j] === b[b.length - 1 - j]) j++
  return Math.max(a.length, b.length) - (i + j) <= Math.max(1, Math.floor(Math.max(a.length, b.length) / 5))
}

/** How well `topic` names `task`: 1 = every word is in the title. A word
 *  found only in the summary counts for less. */
export function topicScore(task: Pick<TaskSummary, 'title' | 'summary'>, topic: string): number {
  const want = words(topic)
  if (!want.length) return 0
  const title = words(task.title || '')
  const titleJoined = title.join('')
  const summary = words(task.summary || '')
  let total = 0
  for (const w of want) {
    if (title.some(t => close(w, t)) || (w.length >= 3 && titleJoined.includes(w))) total += 1
    else if (summary.some(t => close(w, t))) total += 0.5
  }
  return total / want.length
}

/** Owned threads that `topic` could mean, best first (at most `max`).
 *  When one is a clearly better match than the rest, only it is returned.
 *  `current` (the thread you are in) is never a match. */
export function matchTasks(
  tasks: TaskSummary[], topic: string, current?: number, max = 5,
): TaskSummary[] {
  const scored = ownedTasks(tasks)
    .filter(t => t.task_number !== current)
    .map(t => ({ t, s: topicScore(t, topic) }))
    .filter(x => x.s >= 0.6)
    .sort((a, b) => b.s - a.s)
  if (!scored.length) return []
  const best = scored[0].s
  const top = scored.filter(x => x.s === best)
  if (top.length === 1 && (scored.length === 1 || scored[1].s < best)) return [top[0].t]
  return scored.slice(0, max).map(x => x.t)
}

/** Short spoken name for a thread: "task 3741, iOS app". */
export function taskLabel(t: Pick<TaskSummary, 'task_number' | 'title'>): string {
  const title = (t.title || '').trim().replace(/\s+/g, ' ')
  const short = title.length > 60 ? `${title.slice(0, 57).replace(/\s+\S*$/, '')}` : title
  return short ? `task ${t.task_number}, ${short}` : `task ${t.task_number}`
}

/** "I found 3 threads. Number 1, iOS app. … Say number 1 or number 2." */
export function speakChoices(tasks: Pick<TaskSummary, 'task_number' | 'title'>[]): string {
  const items = tasks.map((t, i) => `Number ${i + 1}, ${taskLabel(t)}.`)
  return [`I found ${tasks.length} threads.`, ...items, 'Say number 1, or number 2.'].join(' ')
}

export type NavContext = {
  /** The thread hands-free is running in. */
  current: number
  /** Where "go back" goes (the thread we switched from), if anywhere. */
  from: number | null
  /** The requester's task list, or null when it could not be loaded. */
  tasks: TaskSummary[] | null
  /** The numbered thread list Neo last read out (topic choices or the
   *  "everywhere" card list), for "number 2". */
  choices: number[] | null
}

export type NavDecision = {
  /** Thread to switch to. */
  go?: number
  /** What to say (when not switching, or before). */
  say?: string
  /** New numbered list for the next "number N". */
  choices?: number[] | null
}

/** What a nav command does, given where you are and what you own. */
export function decideNav(cmd: NavCommand, ctx: NavContext): NavDecision {
  switch (cmd.kind) {
    case 'back':
      if (ctx.from == null || ctx.from === ctx.current) return { say: "There's no thread to go back to." }
      return { go: ctx.from }
    case 'goto': {
      if (cmd.hedged) {
        const cands = hedgedCandidates(cmd.task, ctx)
        if (cands.length === 1) return { go: cands[0] }
        if (cands.length > 1) {
          const named = cands.map(n => ctx.tasks?.find(t => t.task_number === n) ?? { task_number: n, title: '' })
          return { say: speakChoices(named), choices: cands }
        }
      }
      if (cmd.task === ctx.current) return { say: `You're already in task ${cmd.task}.` }
      // Unknown list (offline, slow): go anyway — the server still decides
      // what you may open. A loaded list that lacks it means it isn't yours.
      if (ctx.tasks && !ctx.tasks.some(t => t.task_number === cmd.task)) {
        return { say: `I can't find task ${cmd.task} in your threads.` }
      }
      return { go: cmd.task }
    }
    case 'pick': {
      const list = ctx.choices
      if (!list || !list.length) return { say: "There's no list to pick from. Say go to task, and the number." }
      const n = list[cmd.n - 1]
      if (n == null) return { say: `There's no number ${cmd.n}. The list had ${list.length}.` }
      if (n === ctx.current) return { say: `You're already in task ${n}.`, choices: null }
      return { go: n, choices: null }
    }
    case 'topic': {
      if (!ctx.tasks) return { say: "I couldn't load your threads just now. Try go to task, and the number." }
      const hits = matchTasks(ctx.tasks, cmd.topic, ctx.current)
      if (!hits.length) return { say: `I couldn't find a thread of yours about ${cmd.topic}.` }
      if (hits.length === 1) return { go: hits[0].task_number }
      return { say: speakChoices(hits), choices: hits.map(t => t.task_number) }
    }
  }
}

/** What Neo says on arriving in a thread it was asked to switch to. Avery:
 *  say WHERE you are now, then offer the last message ("would you
 *  like me to read the last message?") — a yes reads it (HandsFreeProvider
 *  offerReadLast). `hasLast` false: nothing to offer. */
export function arrivalSpeech(t: Pick<TaskSummary, 'task_number' | 'title'> | null, n: number, hasLast = true): string {
  const where = `Now in ${t ? taskLabel(t) : `task ${n}`}.`
  return hasLast ? `${where} Want me to read the last message?` : `${where} Nothing from Neo here yet.`
}
