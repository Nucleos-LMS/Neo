/**
 * The WORD CURSOR (Avery: "a visual cursor that highlights the
 * actual WORD that's being read, so it picks up there").
 *
 * lib/readCursor reads a reply one paragraph at a time; this goes one level
 * down. For the paragraph playing it knows each spoken word's start time —
 * from ElevenLabs' character alignment when the server has it, else estimated
 * proportionally over the clip — so the provider can ask "which word is
 * sounding at audio.currentTime?", highlight that word on screen, and park an
 * interruption on a WORD rather than "~2s back".
 *
 * Pure: no DOM, no audio. The provider owns both.
 */

/** One word of what the TTS actually says. `start`/`end` index the spoken
 *  text; `norm` is the word folded for matching against the screen. */
export type SpokenWord = { text: string; norm: string; start: number; end: number }

/** Fold a word for matching: lowercase letters and digits only. */
export function normWord(w: string): string {
  return (w || '').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '')
}

/** Split text into words (whitespace-separated runs that hold at least one
 *  letter or digit — a lone "—" or "," is not a word anyone hears). */
export function tokenizeWords(text: string): SpokenWord[] {
  const out: SpokenWord[] = []
  const re = /\S+/g
  let m: RegExpExecArray | null
  const s = text || ''
  while ((m = re.exec(s))) {
    const norm = normWord(m[0])
    if (!norm) continue
    out.push({ text: m[0], norm, start: m.index, end: m.index + m[0].length })
  }
  return out
}

/* Markdown → what the voice says. A port of neo/web/tts.py speakable_text
 * (minus the 4000-char cap, which a paragraph never reaches). The server
 * returns the text it actually spoke; this is only for when it didn't (an
 * older server, or the alignment call failed), so the words line up anyway. */
export function speakableText(md: string): string {
  let t = md || ''
  t = t.replace(/```[\s\S]*?```/g, ' Code block omitted. ')
  t = t.replace(/!\[[^\]]*\]\([^)]*\)/g, '')
  t = t.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
  t = t.replace(/`([^`]*)`/g, '$1')
  t = t.replace(/^\s*\|?[\s:|-]+\|[\s:|-]*$/gm, '')
  t = t.replace(/\|/g, ', ')
  t = t.replace(/^#{1,6}\s+/gm, '')
  t = t.replace(/^\s*>\s?/gm, '')
  t = t.replace(/^\s*([-*_]\s*){3,}$/gm, '')
  t = t.replace(/^(\s*)[-*+]\s+/gm, '$1')
  t = t.replace(/(\*{1,3}|_{1,3})(\S(?:.*?\S)?)\1/g, '$2')
  t = t.replace(/~~(.*?)~~/g, '$1')
  t = t.replace(/https?:\/\/\S+/g, 'a link')
  t = t.replace(/[ \t]+/g, ' ')
  t = t.replace(/\n{3,}/g, '\n\n').trim()
  return t
}

/** ElevenLabs /with-timestamps character alignment, as the server relays it:
 *  `chars` is the text it spoke, `starts[i]` when chars[i] begins (seconds). */
export type Alignment = { chars: string; starts: number[] }

/** Each word's start time from the character alignment. Whitespace may differ
 *  between our text and the alignment's, so both are walked skipping it; any
 *  other disagreement returns null and the caller estimates instead. */
export function wordTimesFromAlignment(text: string, words: SpokenWord[], al: Alignment | null | undefined): number[] | null {
  if (!al || typeof al.chars !== 'string' || !Array.isArray(al.starts)) return null
  if (al.starts.length !== al.chars.length || !words.length) return null
  // timeAt[i] = start time of text[i] (non-whitespace chars only).
  const timeAt = new Map<number, number>()
  let j = 0
  for (let i = 0; i < text.length; i++) {
    const c = text[i]
    if (/\s/.test(c)) continue
    while (j < al.chars.length && /\s/.test(al.chars[j])) j++
    if (j >= al.chars.length || al.chars[j] !== c) return null
    timeAt.set(i, al.starts[j])
    j++
  }
  const out: number[] = []
  for (const w of words) {
    const t = timeAt.get(w.start)
    if (t == null || !Number.isFinite(t)) return null
    out.push(t)
  }
  return monotone(out)
}

/** No alignment: spread the words over the clip by how long they are to say.
 *  Characters are a fair proxy for duration; sentence ends and commas add a
 *  pause's worth. */
export function estimateWordTimes(words: SpokenWord[], durationSec: number): number[] {
  if (!words.length || !(durationSec > 0) || !Number.isFinite(durationSec)) return words.map(() => 0)
  const weight = (w: SpokenWord) => w.text.length + 1 + (/[.!?:;]$/.test(w.text) ? 4 : /[,)]$/.test(w.text) ? 2 : 0)
  const total = words.reduce((s, w) => s + weight(w), 0)
  const out: number[] = []
  let acc = 0
  for (const w of words) {
    out.push((acc / total) * durationSec)
    acc += weight(w)
  }
  return out
}

function monotone(ts: number[]): number[] {
  for (let i = 1; i < ts.length; i++) if (ts[i] < ts[i - 1]) ts[i] = ts[i - 1]
  return ts
}

/** The word sounding at `t`: the last one that has started. -1 before the
 *  first word (the clip's lead-in silence). */
export function wordAt(times: number[], t: number): number {
  let lo = 0
  let hi = times.length - 1
  let ans = -1
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    if (times[mid] <= t) {
      ans = mid
      lo = mid + 1
    } else {
      hi = mid - 1
    }
  }
  return ans
}

/** How far back resume may reach inside a sentence before it settles for a
 *  few words of context instead. */
export const RESUME_SENTENCE_MAX_BACK = 8
export const RESUME_WORDS_BACK = 3

/** Where to resume after being cut off at word `idx`: the start of that
 *  word's sentence, or RESUME_WORDS_BACK words back if the sentence began
 *  more than RESUME_SENTENCE_MAX_BACK words earlier (re-reading a long
 *  sentence from the top is its own annoyance). */
export function resumeWordIndex(words: SpokenWord[], idx: number): number {
  if (!words.length) return 0
  const i = Math.min(Math.max(0, idx), words.length - 1)
  let s = i
  while (s > 0 && !/[.!?]["')\]]*$/.test(words[s - 1].text)) s--
  if (i - s > RESUME_SENTENCE_MAX_BACK) return Math.max(0, i - RESUME_WORDS_BACK)
  return s
}

/** Map each spoken word to a word on screen (by index into `screen`, folded
 *  with normWord), in order. Greedy with a short look-ahead on both sides, so
 *  a spoken-only phrase ("Code block omitted", "a link") or a screen-only one
 *  (a URL, an emoji) is skipped without derailing everything after it.
 *  -1 = this spoken word has no on-screen counterpart. */
export const MATCH_LOOKAHEAD = 6
export function matchWords(spoken: string[], screen: string[]): number[] {
  const out: number[] = new Array(spoken.length).fill(-1)
  let j = 0
  for (let i = 0; i < spoken.length && j < screen.length; i++) {
    if (spoken[i] === screen[j]) {
      out[i] = j++
      continue
    }
    // Look ahead on the screen for this spoken word…
    let found = -1
    for (let k = j + 1; k < Math.min(screen.length, j + 1 + MATCH_LOOKAHEAD); k++) {
      if (screen[k] === spoken[i]) { found = k; break }
    }
    if (found >= 0) {
      out[i] = found
      j = found + 1
      continue
    }
    // …else this spoken word is spoken-only, unless the screen word appears
    // soon in the speech (then the screen word is screen-only; skip it).
    let later = false
    for (let k = i + 1; k < Math.min(spoken.length, i + 1 + MATCH_LOOKAHEAD); k++) {
      if (spoken[k] === screen[j]) { later = true; break }
    }
    // Neither shows up nearby: a substitution ("%" spoken as "percent"),
    // so pair the two and move on together.
    if (!later) out[i] = j++
  }
  return out
}

/** The nearest spoken word at or before `idx` that is on screen, else the
 *  nearest after; -1 when none are. Lets a highlight stay put across a
 *  spoken-only word instead of blinking off. */
export function nearestMapped(map: number[], idx: number): number {
  for (let i = Math.min(idx, map.length - 1); i >= 0; i--) if (map[i] >= 0) return map[i]
  for (let i = Math.max(0, idx + 1); i < map.length; i++) if (map[i] >= 0) return map[i]
  return -1
}

/** Auto-scroll that doesn't fight the reader. Returns how far to scroll the
 *  container (px, + = down) to bring the word back into the comfortable band,
 *  or 0: when the word is already in the band, or the person scrolled
 *  themselves in the last USER_SCROLL_GRACE_MS (they're looking at something;
 *  the word can wait). */
export const USER_SCROLL_GRACE_MS = 4000
export function autoScrollDelta(o: {
  wordTop: number
  wordBottom: number
  viewTop: number
  viewBottom: number
  now: number
  lastUserScrollAt: number
}): number {
  if (o.now - o.lastUserScrollAt < USER_SCROLL_GRACE_MS) return 0
  const h = o.viewBottom - o.viewTop
  if (!(h > 0)) return 0
  // The band: below the top 20%, above the bottom 35% (the composer and
  // the status row live down there).
  const top = o.viewTop + h * 0.2
  const bottom = o.viewBottom - h * 0.35
  const mid = o.viewTop + h * 0.4
  if (o.wordTop >= top && o.wordBottom <= bottom) return 0
  return Math.round(o.wordTop - mid)
}
