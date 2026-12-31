/**
 * "Send." said at the END of a composer dictation is the Enter key (Avery:
 * "…that could be clever. Cool. Thanks. Send." — the
 * word landed in the message instead of sending it).
 *
 * Hands-free already has this (lib/voiceCommands SEND_TAIL, judged
 * per utterance). Dictation is one long take that streams in as Deepgram
 * finals, so the bar is stricter: the send word has to be its OWN sentence —
 * after a sentence break, at the very start, or capitalised the way the
 * recogniser starts a new sentence ("…tomorrow Send."). "Tell him I'll send"
 * (lower-case, mid-thought) is content, and the composer additionally waits
 * for a beat of silence before acting on it (Composer SEND_HOLD_MS).
 *
 * Returns the message with the send command removed, or null when the text
 * doesn't end in one. '' means "Send." was the whole take: nothing to send.
 */
const SEND_WORDS =
  '(?:go ahead and send(?: it| that)?|send it now|send that|send this|send it|send now|send please|please send|send)'
const LEAD = '(?:(?:ok(?:ay)?|alright|and|now|so),?\\s+)?'
// Lead-in + send word + optional closing punctuation, anchored at the end.
const TAIL = new RegExp(`(${LEAD}${SEND_WORDS})[\\s.!?…]*$`, 'i')

export function splitTrailingSend(raw: string): string | null {
  const text = (raw || '').replace(/\s+$/, '')
  const m = text.match(TAIL)
  if (!m || m.index === undefined) return null
  const before = text.slice(0, m.index)
  const phrase = m[1]
  if (before.trim() === '') return ''
  // The phrase must start a sentence. Whitespace is required in every case
  // ("resend." / "Godsend." are words, not commands).
  if (!/\s$/.test(before)) return null
  const prevChar = before.trimEnd().slice(-1)
  const sentenceBreak = /[.!?…:;]/.test(prevChar)
  const startsCapital = /^[A-Z]/.test(phrase)
  if (!sentenceBreak && !startsCapital) return null
  return before.replace(/[\s,;:]+$/, '').trim()
}
