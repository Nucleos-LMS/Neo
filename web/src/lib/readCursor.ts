/**
 * The READING CURSOR (Avery: "if I sneeze in the middle of a longer
 * reply it just stops ... it needs to remember and show a cursor of where it
 * stopped reading").
 *
 * A reply is read one paragraph at a time, so there is always a known place
 * to stand: which paragraph, and how far into its audio. An interruption
 * PARKS the cursor instead of burning the reply. Noise gives the floor back
 * and reading resumes from the cursor on its own; a real message is handled
 * first and then Neo offers to pick up where it left off. "Continue" resumes,
 * "next paragraph" moves the cursor on, "skip" drops the reply.
 *
 * Pure: the provider owns the audio element, this owns the arithmetic.
 */

/** A paragraph shorter than this (a heading, "Here's what changed:") is read
 *  with the one after it, so a list intro and its first item aren't two TTS
 *  round trips with a gap between. */
const MIN_PARA_CHARS = 60

/** Split text into the paragraphs it is read in. Blank lines separate
 *  paragraphs; markdown list items are each their own paragraph. Short
 *  pieces are folded into the NEXT one. Never returns an empty list for
 *  non-empty text. */
export function splitParagraphs(text: string): string[] {
  const raw = (text || '').replace(/\r\n?/g, '\n').trim()
  if (!raw) return []
  const pieces: string[] = []
  for (const block of raw.split(/\n\s*\n+/)) {
    // A run of list items: one paragraph each ("next paragraph" = next item).
    const lines = block.split('\n')
    let cur: string[] = []
    for (const line of lines) {
      if (/^\s*(?:[-*•]|\d+[.)])\s+/.test(line) && cur.length) {
        pieces.push(cur.join('\n'))
        cur = []
      }
      cur.push(line)
    }
    if (cur.length) pieces.push(cur.join('\n'))
  }
  const out: string[] = []
  let carry = ''
  for (const p of pieces.map(s => s.trim()).filter(Boolean)) {
    const joined = carry ? `${carry}\n\n${p}` : p
    if (joined.length < MIN_PARA_CHARS) {
      carry = joined
      continue
    }
    out.push(joined)
    carry = ''
  }
  if (carry) {
    if (out.length) out[out.length - 1] = `${out[out.length - 1]}\n\n${carry}`
    else out.push(carry)
  }
  return out
}

/** Where reading stopped. `offsetSec` is into paragraph `para`'s audio. */
export type ReadCursor = {
  itemId: string
  para: number
  total: number
  offsetSec: number
}

/** Resume a little BEFORE where it stopped so the sentence has context: the
 *  sneeze landed mid-word, and starting exactly there is jarring. Snaps to the
 *  start of the paragraph when it's close to it anyway. */
export const RESUME_BACKUP_SEC = 2
export function resumeOffset(offsetSec: number): number {
  const back = offsetSec - RESUME_BACKUP_SEC
  return back < 1.5 ? 0 : back
}

/** The cursor after "next paragraph"; null = that was the last one. */
export function nextParagraph(c: ReadCursor): ReadCursor | null {
  if (c.para + 1 >= c.total) return null
  return { ...c, para: c.para + 1, offsetSec: 0 }
}

/** The cursor after "previous paragraph" / "back a paragraph". Mid-way into a
 *  paragraph, "back" first means the START of this one (like a music player). */
export function prevParagraph(c: ReadCursor): ReadCursor {
  if (c.offsetSec > 3 || c.para === 0) return { ...c, offsetSec: 0 }
  return { ...c, para: c.para - 1, offsetSec: 0 }
}

/** Plain words of a markdown paragraph, for matching it to what's on screen. */
export function plainWords(md: string): string {
  return (md || '')
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/!\[[^\]]*\]\([^)]*\)/g, ' ')
    .replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/^\s*(?:[-*•]|\d+[.)]|#{1,6})\s+/gm, '')
    .replace(/[*_`>#~|]/g, '')
    .replace(/[^\p{L}\p{N}]+/gu, ' ')
    .trim()
    .toLowerCase()
}

/** Which on-screen block (by its text) shows paragraph `para`: the first block
 *  whose words begin with the paragraph's first few words (or vice versa,
 *  for a paragraph that starts mid-block). -1 when nothing matches — the
 *  marker then stays on the whole message, which is still true. */
export function blockForParagraph(blockTexts: string[], paraText: string): number {
  const want = plainWords(paraText).split(' ').slice(0, 6).join(' ')
  if (!want) return -1
  for (let i = 0; i < blockTexts.length; i++) {
    const have = plainWords(blockTexts[i])
    if (!have) continue
    if (have.startsWith(want) || (have.length >= 12 && want.startsWith(have.slice(0, Math.min(have.length, want.length))))) return i
  }
  for (let i = 0; i < blockTexts.length; i++) {
    if (plainWords(blockTexts[i]).includes(want)) return i
  }
  return -1
}

/** "Fast" commands: the ones a person says ON THEIR OWN to steer playback.
 *  These are acted on the moment the live transcript shows them plus a short
 *  pause (FAST_COMMAND_SILENCE_MS), instead of the full end-of-utterance
 *  silence + transcript finalize round trip (Avery: "it takes way
 *  too long to process the commands"). Content-bearing commands ("send it",
 *  card picks) still go the normal way. */
export const FAST_COMMAND_SILENCE_MS = 350
export const FAST_KINDS = ['stop', 'skip', 'nextPara', 'prevPara', 'repeat', 'resume', 'pause'] as const
export type FastKind = (typeof FAST_KINDS)[number]
export function isFastKind(k: string): k is FastKind {
  return (FAST_KINDS as readonly string[]).includes(k)
}

/** What Neo says once it has answered an interruption and the reply it cut
 *  off is still parked. Short on purpose: it's said every time. */
export const RESUME_OFFER = 'Want me to pick up where I left off? Say continue.'
