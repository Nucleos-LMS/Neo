import { useEffect, useState } from 'react'
import { NeoAvatar } from './Avatar'
import { StatusCycler } from './StatusCycler'

/** Live m:ss (or h:mm:ss) elapsed since `startedAt` (epoch seconds), ticking
 *  once a second. Returns '' when there's no valid start time. */
function useElapsed(startedAt?: number): string {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!startedAt) return
    const id = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(id)
  }, [startedAt])
  if (!startedAt) return ''
  const secs = Math.max(0, Math.floor(now / 1000 - startedAt))
  const h = Math.floor(secs / 3600)
  const m = Math.floor((secs % 3600) / 60)
  const s = secs % 60
  const mm = String(m).padStart(h ? 2 : 1, '0')
  const ss = String(s).padStart(2, '0')
  return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`
}

/**
 * Inline "Neo is working" placeholder bubble. Drops into the chat thread
 * while a background tool call is in flight. The cycling icon telegraphs
 * what kind of work is happening; the verb on the right is hand-set per
 * call site ("Looking through Drive…", "Drafting reply…", etc.). When
 * `startedAt` is given, a live elapsed timer shows how long the turn has
 * been running — so a slow response reads as "still working (3:12)", not
 * "maybe stuck".
 */
export function NeoThinking({
  verb = 'Working on it',
  startedAt,
  activity,
  onStop,
  stopping,
}: {
  verb?: string
  startedAt?: number
  /** Live narration from the run transcript — what Neo is doing right now
   *  ("Bash — npm run build", a snippet of its reasoning, …). Updates with
   *  the poll, so a 49-minute think reads as a moving story, not a spinner. */
  activity?: string | null
  /** When given, shows an inline Stop control next to the elapsed timer —
   *  the only way to interrupt a turn that's gone quiet instead of waiting
   *  it out (Avery: a 13-minute silent lockup with no
   *  way to cut it off). Omit to render the plain read-only indicator. */
  onStop?: () => void
  stopping?: boolean
}) {
  const elapsed = useElapsed(startedAt)
  return (
    <div className="flex min-w-0 items-start gap-3 px-4 sm:px-8">
      <NeoAvatar size="md" />
      {/* min-w-0 at every flex level or a long unbreakable activity string
          (a path, a URL) blows the bubble past the viewport instead of
          truncating (the owner's cropped-page screenshot). */}
      <div className="flex min-w-0 max-w-[36rem] flex-col">
        <div className="mb-1 flex items-center gap-2 text-2xs text-ink-muted">
          <span className="font-medium text-ink-soft">Neo</span>
        </div>
        {/* max-w-full on the BUBBLE (not just the line inside it): a self-start
            flex item sizes to its content and quietly overflows the column
            otherwise — the truncate attempt still pushed the page wide. The
            activity line now WRAPS within the message column instead
            (overflow-wrap:anywhere handles unbreakable paths/URLs). */}
        <div className="flex min-w-0 max-w-full flex-col gap-1 self-start rounded-card border border-line bg-paper px-3 py-2 shadow-soft">
          <div className="flex items-center gap-2">
            <StatusCycler status="pending" size={16} />
            <span className="whitespace-nowrap text-[14px] text-ink-soft">{verb}…</span>
            {elapsed && (
              <span className="font-mono text-[12px] tabular-nums text-ink-muted">{elapsed}</span>
            )}
            {onStop && (
              <button
                type="button"
                onClick={onStop}
                disabled={stopping}
                aria-label="Stop this run"
                className="ml-1 rounded-full border border-line px-2 py-0.5 text-[11px] font-medium text-ink-muted hover:border-red-300 hover:bg-red-50 hover:text-red-600 disabled:opacity-50"
              >
                {stopping ? 'Stopping…' : 'Stop'}
              </button>
            )}
          </div>
          {/* Always render the line (reserved height) — activity flicking
              between text and null resized the block every few polls, which
              read as a scroll jump on iOS (no native scroll anchoring). */}
          <div className="min-h-[1.1rem] min-w-0 max-w-full whitespace-normal break-words pl-6 text-[12px] italic leading-snug text-ink-muted [overflow-wrap:anywhere]">
            {activity ?? '\u00A0'}
          </div>
        </div>
      </div>
    </div>
  )
}
