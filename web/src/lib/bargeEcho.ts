/**
 * After a barge-in, was what the mic caught really the person — or Neo's own
 * voice leaking back from the speaker, or noise the transcriber turned into a
 * word?
 *
 * On speaker the gate can trip on Neo's own reading; the clip it captured
 * then transcribes as Neo's own sentence, and that used to be appended as a
 * NEW message from the user, so the reply never resumed.
 * Speech-to-text also invents short phrases from pure noise ("Thank you.",
 * "you", "Bye.") and a sneeze comes back as "bless you".
 *
 * Callers check spoken COMMANDS first ("next", "stop" may well be words in
 * the paragraph); this only decides the leftover "new message" case.
 */
const NOISE_PHRASES = new Set([
  'you', 'thank you', 'thanks', 'thank you very much', 'thank you for watching', 'thanks for watching',
  'bye', 'bye bye', 'uh', 'um', 'umm', 'uh huh', 'hmm', 'hm', 'mm', 'mhm', 'mm hmm', 'ah', 'oh', 'huh', 'eh',
  'bless you', 'achoo', 'ahem', 'music', 'applause', 'laughter', 'silence', 'cough', 'sneeze',
])

export function words(s: string): string[] {
  return s.toLowerCase().replace(/[’']/g, '').replace(/[^a-z0-9]+/g, ' ').trim().split(' ').filter(Boolean)
}

/** True when `heard` (transcribed right after a barge) is noise or Neo's own
 *  words from `reading` (the paragraph(s) being read when it tripped). */
export function isEchoOrNoise(heard: string, reading: string): boolean {
  const w = words(heard)
  if (!w.length) return true
  if (NOISE_PHRASES.has(w.join(' '))) return true
  const read = new Set(words(reading))
  if (!read.size) return false
  const hits = w.filter(x => read.has(x)).length
  // One stray word Neo just said, or mostly Neo's own sentence.
  if (w.length === 1) return hits === 1
  return hits / w.length >= 0.7
}
