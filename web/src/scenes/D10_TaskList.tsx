import { useState } from 'react'
import clsx from 'clsx'
import {
  MagnifyingGlass,
  Plus,
  CaretRight,
  Funnel,
} from '@phosphor-icons/react'
import { PEOPLE, SELF, type Person } from '../lib/people'
import { Avatar, NeoAvatar } from '../components/Avatar'
import { StatusCycler } from '../components/StatusCycler'

type Source = 'echo' | 'slack' | 'clickup' | 'calendar' | 'meetings'
type Status = 'pending' | 'done' | 'idle'

type Task = {
  num: number
  title: string
  source: Source
  status: Status
  owner: Person
  participants?: Person[]
  freshness: string
  preview: string
}

const TASKS: Task[] = [
  {
    num: 1162,
    title: 'Acme Q3 RFP — collaborative review',
    source: 'echo',
    status: 'pending',
    owner: SELF,
    participants: [SELF, PEOPLE.morgan, PEOPLE.riley, PEOPLE.jordan],
    freshness: '2 min ago',
    preview: 'Checking with Alex Chen before answering that…',
  },
  {
    num: 1149,
    title: 'Heads-up to #acme-ops about cluster downtime',
    source: 'slack',
    status: 'pending',
    owner: SELF,
    freshness: '18 min ago',
    preview: 'Drafted in #acme-ops + DM to Morgan Lee · awaiting Send',
  },
  {
    num: 1147,
    title: 'Quarterly sync with Riley',
    source: 'calendar',
    status: 'pending',
    owner: SELF,
    freshness: '32 min ago',
    preview: 'Calendar invite drafted · Tue Jun 9, 2pm PT',
  },
  {
    num: 1145,
    title: 'Acme reseller agreement — next steps',
    source: 'echo',
    status: 'pending',
    owner: SELF,
    freshness: '1 hr ago',
    preview: 'Email draft to Morgan Lee · 3 conflict-free call slots proposed',
  },
  {
    num: 1138,
    title: 'Meeting follow-ups · May 28 strategy sync',
    source: 'meetings',
    status: 'done',
    owner: SELF,
    freshness: '2 hr ago',
    preview: '5 follow-ups extracted · all assigned · 0 pending',
  },
  {
    num: 1133,
    title: 'Refactor billing webhook signature check',
    source: 'clickup',
    status: 'idle',
    owner: PEOPLE.casey,
    freshness: 'yesterday',
    preview: 'CU-1001 · assigned to Casey Morgan · waiting on Stripe response',
  },
  {
    num: 1129,
    title: 'Triage · weekly inbox digest',
    source: 'echo',
    status: 'done',
    owner: SELF,
    freshness: 'yesterday',
    preview: '3 actionable · 7 FYI · 8 archived',
  },
]

const SOURCE_META: Record<
  Source,
  { label: string; color: string; bg: string }
> = {
  echo:     { label: 'Neo',     color: 'text-ink',       bg: 'bg-bubble' },
  slack:    { label: 'Slack',    color: 'text-purple-deep',    bg: 'bg-purple-soft' },
  clickup:  { label: 'ClickUp',  color: 'text-pink',      bg: 'bg-pink-soft' },
  calendar: { label: 'Calendar', color: 'text-blue-deep',      bg: 'bg-blue-soft' },
  meetings: { label: 'Meetings', color: 'text-green-deep',     bg: 'bg-green-soft' },
}

const FILTERS: Array<'All' | 'Neo' | 'Slack' | 'ClickUp' | 'Calendar' | 'Meetings'> = [
  'All', 'Neo', 'Slack', 'ClickUp', 'Calendar', 'Meetings',
]

export function D10_TaskList() {
  const [filter, setFilter] = useState<typeof FILTERS[number]>('All')

  const tasks =
    filter === 'All'
      ? TASKS
      : TASKS.filter(t => SOURCE_META[t.source].label === filter)

  return (
    <main className="min-h-dvh bg-canvas text-ink">
      {/* Top bar */}
      <header className="edge-solid sticky top-0 z-10 border-b border-line bg-canvas/85 backdrop-blur">
        <div className="mx-auto flex max-w-[64rem] items-center gap-3 px-4 py-3 sm:px-8">
          <NeoAvatar size="sm" />
          <h1 className="text-[18px] font-medium text-ink">Tasks</h1>
          <span className="text-2xs text-ink-muted tnum">{tasks.length} active</span>

          <div className="ml-auto flex items-center gap-2">
            <div className="relative">
              <MagnifyingGlass
                size={14}
                weight="bold"
                className="absolute left-2.5 top-1/2 -translate-y-1/2 text-ink-muted"
                aria-hidden="true"
              />
              <input
                type="search"
                placeholder="Search tasks…"
                className="w-[14rem] rounded-pill border border-line bg-paper py-1.5 pl-8 pr-3 text-sm placeholder:text-ink-muted focus:border-blue focus:outline-none"
              />
            </div>
            <button
              type="button"
              className="inline-flex items-center gap-1.5 rounded-pill bg-ink px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-canvas hover:brightness-110 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
            >
              <Plus size={13} weight="bold" />
              New
            </button>
          </div>
        </div>

        {/* Filters */}
        <div className="mx-auto flex max-w-[64rem] items-center gap-2 overflow-x-auto px-4 pb-3 sm:px-8">
          <Funnel size={13} weight="duotone" className="text-ink-muted shrink-0" />
          {FILTERS.map(f => (
            <button
              key={f}
              type="button"
              onClick={() => setFilter(f)}
              className={clsx(
                'rounded-pill border px-2.5 py-1 text-2xs font-medium uppercase tracking-wide',
                'transition-colors duration-[var(--duration-base)] ease-humanist',
                'focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
                filter === f
                  ? 'border-ink bg-ink text-canvas'
                  : 'border-line2 bg-paper text-ink-soft hover:border-ink/30',
              )}
            >
              {f}
            </button>
          ))}
        </div>
      </header>

      <ul className="mx-auto max-w-[64rem] divide-y divide-line px-4 sm:px-8">
        {tasks.map(t => (
          <li key={t.num}>
            <button
              type="button"
              onClick={() => (window.location.hash = 'D2')}
              className={clsx(
                'group flex w-full items-start gap-3 py-4 text-left',
                'hover:bg-bubble/40 focus:outline-none focus-visible:bg-bubble/40',
                'rounded-card -mx-2 px-2 transition-colors',
              )}
            >
              <div className="pt-0.5">
                <StatusCycler status={t.status} size={16} />
              </div>
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2 text-2xs uppercase tracking-wide text-ink-muted tnum">
                  <span className="font-mono">#{t.num}</span>
                  <span aria-hidden="true">·</span>
                  <span
                    className={clsx(
                      'rounded-pill px-1.5 py-0.5 font-medium normal-case tracking-normal',
                      SOURCE_META[t.source].bg,
                      SOURCE_META[t.source].color,
                    )}
                  >
                    {SOURCE_META[t.source].label}
                  </span>
                  <span aria-hidden="true">·</span>
                  <span>{t.freshness}</span>
                </div>
                <p className="mt-0.5 truncate text-[15px] font-medium text-ink">
                  {t.title}
                </p>
                <p className="mt-0.5 truncate text-[13px] text-ink-soft">{t.preview}</p>
              </div>
              <div className="flex items-center gap-3 pt-1">
                {t.participants && t.participants.length > 1 ? (
                  <div className="flex -space-x-1.5">
                    {t.participants.slice(0, 3).map(p => (
                      <Avatar key={p.id} person={p} size="xs" className="ring-2 ring-canvas" />
                    ))}
                    {t.participants.length > 3 && (
                      <span className="inline-flex h-5 w-5 items-center justify-center rounded-pill bg-line text-[9px] font-medium text-ink-soft ring-2 ring-canvas">
                        +{t.participants.length - 3}
                      </span>
                    )}
                  </div>
                ) : (
                  <Avatar person={t.owner} size="sm" />
                )}
                <CaretRight
                  size={14}
                  weight="bold"
                  className="text-ink-muted opacity-0 transition-opacity group-hover:opacity-100"
                />
              </div>
            </button>
          </li>
        ))}
      </ul>

      <div className="mx-auto max-w-[64rem] px-4 py-12 sm:px-8 text-center text-2xs text-ink-muted">
        Showing {tasks.length} of {TASKS.length} tasks
      </div>
    </main>
  )
}
