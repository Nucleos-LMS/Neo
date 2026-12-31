import clsx from 'clsx'
import { Robot } from '@phosphor-icons/react'
import type { BotTaskRef, BotWorkerRef } from './api'
import { kindLabel } from './format'
import { fmtRelative } from '../../lib/live'

/* Task-list bot details: "I wanna see bots indicated as
 * such and maybe showing a few key bot details. Like red, green or other
 * color dots to indicate number of workers and status, which collapses into
 * x Num if it starts to get too long."
 *
 * Status vocabulary is the backend's TeamStatus (bots._team_row_status: the
 * same classifier as the bot page's live grid). The colours are the bot page's
 * Team grid palette so the two surfaces read alike (Avery: "why does
 * Neo not show like eighteen green if these dones are all green?"):
 * blue = running, green = done, amber = waiting (on you or for input),
 * red = stalled/dead, grey = idle. */

export type WorkerTone = 'blue' | 'green' | 'amber' | 'red' | 'grey'

export function workerTone(status: string | undefined | null): WorkerTone {
  switch (status) {
    case 'running': return 'blue'
    case 'done': return 'green'
    case 'asked_input':
    case 'waiting_you': return 'amber'
    case 'stalled':
    case 'failed':
    case 'dead': return 'red'
    default: return 'grey'
  }
}

const TONE_DOT: Record<WorkerTone, string> = {
  blue: 'bg-blue',
  green: 'bg-green',
  amber: 'bg-amber',
  red: 'bg-red',
  grey: 'bg-ink-muted opacity-60',
}
const TONE_WORD: Record<WorkerTone, string> = {
  blue: 'running',
  green: 'done',
  amber: 'waiting',
  red: 'stalled',
  grey: 'idle',
}
// Needs-attention first, then live work, then finished, then idle.
const TONE_ORDER: WorkerTone[] = ['red', 'amber', 'blue', 'green', 'grey']

/** Past this many workers the dots collapse into "● 12" per colour. */
export const MAX_DOTS = 6

export function groupWorkers(workers: BotWorkerRef[]): { tone: WorkerTone; n: number }[] {
  const counts: Record<WorkerTone, number> = { red: 0, amber: 0, blue: 0, green: 0, grey: 0 }
  for (const w of workers) counts[workerTone(w.status)] += 1
  return TONE_ORDER.filter(t => counts[t] > 0).map(t => ({ tone: t, n: counts[t] }))
}

function summary(groups: { tone: WorkerTone; n: number }[], total: number): string {
  const parts = groups.map(g => `${g.n} ${TONE_WORD[g.tone]}`)
  return `${total} worker${total === 1 ? '' : 's'}: ${parts.join(', ')}`
}

/** One dot per worker, or grouped counts once there are more than MAX_DOTS. */
export function WorkerDots({ workers, className }: { workers: BotWorkerRef[]; className?: string }) {
  if (!workers.length) return null
  const groups = groupWorkers(workers)
  const label = summary(groups, workers.length)
  const collapsed = workers.length > MAX_DOTS
  const ordered = collapsed ? [] : [...workers].sort(
    (a, b) => TONE_ORDER.indexOf(workerTone(a.status)) - TONE_ORDER.indexOf(workerTone(b.status)))
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      data-worker-dots={collapsed ? 'grouped' : 'dots'}
      className={clsx('inline-flex shrink-0 items-center gap-1 normal-case tracking-normal', className)}
    >
      {collapsed
        ? groups.map(g => (
            <span key={g.tone} data-tone={g.tone} className="inline-flex items-center gap-0.5 tnum">
              <span className={clsx('h-2 w-2 rounded-full', TONE_DOT[g.tone])} />
              <span className="text-[11px] font-medium text-ink-soft">{g.n}</span>
            </span>
          ))
        : ordered.map(w => (
            <span
              key={w.task}
              data-tone={workerTone(w.status)}
              className={clsx('h-2 w-2 rounded-full', TONE_DOT[workerTone(w.status)])}
            />
          ))}
    </span>
  )
}

/** "Ran weekly plan 2h ago" / "Last run failed 1d ago": or '' when unknown. */
export function lastRunText(b: BotTaskRef): string {
  const r = b.last_run
  if (!r) return ''
  const secs = r.at ? Date.parse(r.at) / 1000 : NaN
  const when = Number.isFinite(secs) ? fmtRelative(secs) : ''
  const kind = kindLabel(r.kind || 'round').toLowerCase()
  if (r.state === 'failed' || r.state === 'blocked') {
    return `Last ${kind} ${r.state}${when ? ` ${when}` : ''}`
  }
  if (['queued', 'running', 'grading'].includes(r.state)) return `Running ${kind}`
  return `Ran ${kind}${when ? ` ${when}` : ''}`
}

/** The stronger "this is a bot" marker for a task row: a filled BOT pill with
 *  the bot's name and role, plus (home row) worker dots and the last run.
 *  `thin` drops the words down to the pill + dots so a 40px row still fits. */
export function BotRowBadge({ bot, onOpen, href, thin = false }: {
  bot: BotTaskRef
  href: string
  onOpen: (e: React.MouseEvent) => void
  thin?: boolean
}) {
  const role = bot.role === 'home' ? 'home' : 'worker'
  const paused = bot.state === 'paused'
  const workers = bot.role === 'home' ? (bot.workers ?? []) : []
  const run = bot.role === 'home' ? lastRunText(bot) : ''
  const runBad = /failed|blocked/.test(run)
  const selfTone = bot.role === 'team' && bot.status ? workerTone(bot.status) : null
  return (
    <span
      className={clsx('inline-flex items-center gap-1.5 normal-case tracking-normal', thin ? 'min-w-0 shrink' : 'max-w-full')}
      data-bot-badge={bot.role}
    >
      <a
        href={href}
        data-task-bot={bot.slug}
        onPointerDown={e => e.stopPropagation()}
        onPointerUp={e => e.stopPropagation()}
        onClick={onOpen}
        title={bot.role === 'home' ? `${bot.name} bot's home thread` : `Worker thread of the ${bot.name} bot`}
        aria-label={`Open the ${bot.name} bot`}
        className={clsx(
          'inline-flex min-w-0 max-w-[12rem] shrink items-center gap-1 rounded-pill px-1.5 py-0.5 text-[11px] font-semibold hover:underline',
          paused ? 'bg-bubble text-ink-soft' : 'bg-purple-soft text-purple-deep',
        )}
      >
        <Robot size={12} weight="fill" className="shrink-0" />
        <span className={clsx('truncate', thin && 'hidden sm:inline')}>{bot.name}</span>
      </a>
      {!thin && (
        <span className="shrink-0 text-[11px] text-ink-muted" data-bot-role>
          {role}{paused ? ' · paused' : ''}
        </span>
      )}
      {selfTone && (
        <span
          role="img"
          aria-label={`worker ${bot.status}`}
          title={`Worker ${(bot.status ?? '').replace(/_/g, ' ')}`}
          data-tone={selfTone}
          className={clsx('h-2 w-2 shrink-0 rounded-full', TONE_DOT[selfTone])}
        />
      )}
      <WorkerDots workers={workers} />
      {!thin && run && (
        <span
          className={clsx('hidden truncate text-[11px] sm:inline', runBad ? 'text-red-600' : 'text-ink-muted')}
          data-bot-last-run
        >
          {run}
        </span>
      )}
    </span>
  )
}
