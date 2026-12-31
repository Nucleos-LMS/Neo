/**
 * What the composer says while words are in flight but none are on screen yet
 * (Avery, handoff from an earlier task: right after a send he kept
 * talking, the mic meter moved, and the input box stayed blank — "at least
 * show a little spinner … 'processing'").
 *
 * Two dead zones, both real:
 *  - HEARING: speech is being captured but no live text is coming back (the
 *    live transcript is cooling down, still connecting, or failed this take).
 *    The words arrive when the utterance ends, via the prerecorded path.
 *  - PROCESSING: a finished utterance is still being transcribed / applied.
 *
 * Once live words ARE showing (`interim`), they are the proof: no hint.
 */
export type ProcessingHint = 'hearing' | 'processing' | null

export function processingHint(s: {
  active: boolean
  /** Voice detected in the current capture. */
  hearing: boolean
  /** Finished utterances still being transcribed. */
  pending: number
  /** Live words on screen right now. */
  interim: string
}): ProcessingHint {
  if (!s.active || s.interim.trim()) return null
  if (s.pending > 0) return 'processing'
  if (s.hearing) return 'hearing'
  return null
}

export function processingLabel(h: ProcessingHint): string {
  if (h === 'processing') return 'Processing…'
  if (h === 'hearing') return 'Hearing you…'
  return ''
}
