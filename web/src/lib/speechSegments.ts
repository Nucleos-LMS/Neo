/**
 * What hands-free synthesizes, one clip at a time.
 *
 * FIRST SENTENCE FIRST (voice design, P3 / gap G3): reading
 * already went a paragraph at a time (lib/readCursor), but the first sound
 * still waited for the WHOLE first paragraph to be synthesized. Here the first
 * paragraph's first sentence becomes its own segment, so the first audible
 * word waits for one sentence — streamed, when the server streams — while
 * the rest of that paragraph is fetched behind it as it plays.
 *
 * Deterministic on purpose: a parked read cursor stores a segment INDEX, and
 * resuming recomputes the segments from the same text.
 */
import { splitParagraphs } from './readCursor'
import { estimateWordTimes, type SpokenWord } from './wordCursor'

/** A first sentence shorter than this ("Sure.") isn't worth its own clip: the
 *  seam between two clips costs more than it saves. */
export const MIN_FIRST_SENTENCE_CHARS = 12
/** Nor is splitting a paragraph whose remainder is this short. */
export const MIN_REST_CHARS = 40

// Words whose trailing dot doesn't end a sentence.
const ABBREV = new Set([
  'mr', 'mrs', 'ms', 'dr', 'prof', 'sr', 'jr', 'st', 'vs', 'etc', 'inc', 'ltd', 'co',
  'e.g', 'i.e', 'a.m', 'p.m', 'u.s', 'u.k', 'no', 'approx', 'dept', 'est', 'fig', 'jan',
  'feb', 'mar', 'apr', 'jun', 'jul', 'aug', 'sep', 'sept', 'oct', 'nov', 'dec',
])

/** Index just past the first sentence's terminator (and any closing quote or
 *  bracket), or -1 when the text has no sentence break before its end. */
export function firstSentenceEnd(text: string): number {
  const re = /[.!?…]+["'”’)\]]*(?=\s+\S)/g
  let m: RegExpExecArray | null
  while ((m = re.exec(text))) {
    const at = m.index
    const end = at + m[0].length
    if (m[0][0] === '.') {
      // "3.5" never matches (lookahead needs whitespace); check the word
      // before the dot for an abbreviation or a single initial ("J. Smith").
      const before = /([A-Za-z.]+)$/.exec(text.slice(0, at))
      const word = before ? before[1].toLowerCase() : ''
      if (ABBREV.has(word) || /^[a-z]$/i.test(word)) continue
    }
    // The next word should look like a new sentence: a capital, digit, quote
    // or list/markdown mark — not "...and then. continued" lower-case runs.
    const next = text.slice(end).trimStart()[0] ?? ''
    if (/[a-z]/.test(next)) continue
    return end
  }
  return -1
}

/** [first sentence, rest] of a paragraph, or null when it isn't worth it. */
export function splitFirstSentence(para: string): [string, string] | null {
  const end = firstSentenceEnd(para)
  if (end < 0) return null
  const first = para.slice(0, end).trim()
  const rest = para.slice(end).trim()
  if (first.length < MIN_FIRST_SENTENCE_CHARS || rest.length < MIN_REST_CHARS) return null
  return [first, rest]
}

/** The reply's segments in reading order: paragraphs (lib/readCursor), with
 *  the FIRST paragraph's first sentence split off on its own. */
export function speechSegments(text: string): string[] {
  const segs = splitParagraphs(text)
  if (!segs.length) return segs
  const split = splitFirstSentence(segs[0])
  return split ? [...split, ...segs.slice(1)] : segs
}

/** Seconds a clip of `text` will take, before its real duration is known — a
 *  streamed MP3 reports duration Infinity until it has fully arrived, and a
 *  streamed clip carries no alignment. ElevenLabs reads at roughly 15
 *  characters a second; the word cursor swaps in the real duration the moment
 *  the element knows it. */
export const SPOKEN_CHARS_PER_SEC = 15
export function estimateClipSeconds(text: string): number {
  const n = (text || '').trim().length
  return n ? Math.max(0.6, n / SPOKEN_CHARS_PER_SEC) : 0
}

/** A clip's word timing as the word cursor holds it (HandsFreeProvider's
 *  SegTiming). `provisional`: the times are a text-length guess, to be
 *  replaced once the element knows the clip's real duration. */
export type ClipTiming = {
  words: SpokenWord[]
  times: number[] | null
  aligned: boolean
  streamed?: boolean
  provisional?: boolean
  speech?: string
}

/** Fill in / correct `tm.times` for a clip with no alignment, given what the
 *  audio element knows about its duration right now. True when it changed.
 *  - aligned (ElevenLabs gave per-character times): never touched;
 *  - duration known: spread the words over it (replacing a guess);
 *  - STREAMED and duration not known yet (Infinity/NaN while it arrives):
 *    a provisional guess from the text, so the highlight moves from the
 *    first word instead of waiting for the whole clip to download. */
export function settleTimes(tm: ClipTiming, durationSec: number): boolean {
  if (tm.aligned) return false
  if (Number.isFinite(durationSec) && durationSec > 0) {
    if (tm.times && !tm.provisional) return false
    tm.times = estimateWordTimes(tm.words, durationSec)
    tm.provisional = false
    return true
  }
  if (!tm.times && tm.streamed) {
    const guess = estimateClipSeconds(tm.speech ?? tm.words.map(w => w.text).join(' '))
    if (!(guess > 0)) return false
    tm.times = estimateWordTimes(tm.words, guess)
    tm.provisional = true
    return true
  }
  return false
}
