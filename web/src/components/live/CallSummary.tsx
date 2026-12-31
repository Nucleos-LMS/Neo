/**
 * The end-of-call row — what a finished voice call leaves behind in the thread.
 *
 * It is deliberately a quiet rule, not a card. The call's CONTENT is already
 * in the thread as ordinary messages (that is the whole point of the
 * transports work: a spoken turn is a turn), so this row says only the thing
 * the messages cannot — that those turns were spoken, and for how long. A card
 * here would imply there was something left to act on.
 */
export function CallSummary({
  durationSecs,
  turns,
  replyMsMedian,
}: {
  durationSecs?: number
  turns?: number
  replyMsMedian?: number | null
}) {
  const bits: string[] = []
  if (durationSecs != null) bits.push(fmtDuration(durationSecs))
  if (turns != null) bits.push(`${turns} turn${turns === 1 ? '' : 's'}`)
  // Median reply time is shown only when it is worth knowing: a call where
  // Neo answered promptly needs no number, a sluggish one does.
  if (replyMsMedian != null && replyMsMedian >= 5000) {
    bits.push(`~${Math.round(replyMsMedian / 1000)}s replies`)
  }
  return (
    <div className="my-2 flex items-center gap-2 px-2 text-[11px] text-ink-soft/70">
      <span aria-hidden className="h-px flex-1 bg-ink-soft/15" />
      <span className="whitespace-nowrap">
        {/* The handset reads as "this was a call" faster than the word does. */}
        <span aria-hidden>📞 </span>
        Call ended{bits.length > 0 ? ` · ${bits.join(' · ')}` : ''}
      </span>
      <span aria-hidden className="h-px flex-1 bg-ink-soft/15" />
    </div>
  )
}

function fmtDuration(secs: number): string {
  const s = Math.max(0, Math.round(secs))
  const m = Math.floor(s / 60)
  return m > 0 ? `${m}m ${s % 60}s` : `${s}s`
}
