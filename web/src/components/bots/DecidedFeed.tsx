import { useCallback, useState } from 'react'
import { Link } from 'react-router-dom'
import clsx from 'clsx'
import { getEvents } from '../../pages/bots/api'
import type { BotEvent } from '../../pages/bots/types'
import { absTime, EVENT_LABEL, kindLabel, relTime } from '../../pages/bots/format'
import { usePoll } from './usePoll'

export const EVENTS_POLL_MS = 15000

/* "DECIDED FOR YOU": every automatic answer, evaluation and spawn the bot
 * made, with its why, linking to the task. Hidden entirely on a backend
 * without the events route. */

const FILTERS: { key: string; label: string; kinds: string[] | null }[] = [
  { key: 'all', label: 'All', kinds: null },
  { key: 'answer', label: 'Answers', kinds: ['answer', 'nudge'] },
  { key: 'evaluate', label: 'Evaluations', kinds: ['evaluate', 'close'] },
  { key: 'spawn', label: 'New threads', kinds: ['spawn'] },
  { key: 'notify', label: 'Notices', kinds: ['notify', 'pause', 'round'] },
]

export function filterEvents(events: BotEvent[], key: string): BotEvent[] {
  const f = FILTERS.find(x => x.key === key)
  if (!f || !f.kinds) return events
  return events.filter(e => f.kinds!.includes(e.kind))
}

const KIND_DOT: Record<string, string> = {
  answer: 'bg-purple', nudge: 'bg-purple', evaluate: 'bg-green', close: 'bg-green',
  spawn: 'bg-blue', notify: 'bg-orange', pause: 'bg-amber', round: 'bg-teal',
}

export function DecidedFeed({ slug, limit = 50 }: { slug: string; limit?: number }) {
  const fetcher = useCallback((s: AbortSignal) => getEvents(slug, limit, s), [slug, limit])
  const { value, missing } = usePoll(`events:${slug}:${limit}`, fetcher, EVENTS_POLL_MS)
  const [filter, setFilter] = useState('all')
  if (missing) return null
  const events = value?.events ?? null
  const shown = events ? filterEvents(events, filter) : []

  return (
    <section aria-labelledby="decided-h" className="rounded-card border border-line bg-surface p-4 shadow-soft" data-testid="decided-feed">
      <div className="flex items-baseline justify-between gap-3">
        <h2 id="decided-h" className="text-[15px] font-semibold text-ink">Decided for you</h2>
        {events && events.length > 0 && <span className="text-2xs text-ink-muted">{events.length} recent</span>}
      </div>
      <div role="group" aria-label="Filter decisions" className="-mx-1 mt-2 flex gap-1.5 overflow-x-auto px-1 pb-1">
        {FILTERS.map(f => (
          <button
            key={f.key}
            type="button"
            aria-pressed={filter === f.key}
            onClick={() => setFilter(f.key)}
            className={clsx(
              'h-8 shrink-0 rounded-pill px-3 text-[12px] font-medium',
              filter === f.key ? 'bg-ink text-canvas' : 'bg-bubble text-ink-soft',
            )}
          >
            {f.label}
          </button>
        ))}
      </div>
      {events == null ? (
        <p className="mt-2 text-[13px] text-ink-muted">Loading…</p>
      ) : shown.length === 0 ? (
        <p className="mt-2 text-[13px] text-ink-muted" data-testid="decided-empty">
          {events.length === 0
            ? 'No automatic decisions yet. When a team thread asks a question or finishes, the bot answers or evaluates it within the plan, and the reason shows up here.'
            : 'Nothing of this kind yet.'}
        </p>
      ) : (
        <ol className="mt-2 divide-y divide-line">
          {shown.map(e => (
            <li key={e.id} className="flex gap-2.5 py-2.5" data-testid="decided-event" data-kind={e.kind}>
              <span aria-hidden className={clsx('mt-1.5 size-2 shrink-0 rounded-full', KIND_DOT[e.kind] ?? 'bg-ink-muted')} />
              <div className="min-w-0 flex-1">
                <p className="flex flex-wrap items-baseline gap-x-1.5 text-[12px] text-ink-muted">
                  <span className="font-semibold text-ink-soft">{EVENT_LABEL[e.kind] ?? kindLabel(e.kind)}</span>
                  {e.task != null && (
                    <Link to={`/tasks/${e.task}`} className="font-medium text-blue-deep hover:underline">#{e.task}</Link>
                  )}
                  <span className="ml-auto tnum" title={absTime(e.at)}>{relTime(e.at)}</span>
                </p>
                <p className="text-[13px] text-ink">{e.summary}</p>
                {e.why && <p className="mt-0.5 text-[12px] text-ink-soft"><span className="font-medium">Why:</span> {e.why}</p>}
              </div>
            </li>
          ))}
        </ol>
      )}
    </section>
  )
}
