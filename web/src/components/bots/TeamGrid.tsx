import { useCallback, useEffect } from 'react'
import { Link } from 'react-router-dom'
import clsx from 'clsx'
import { getTeamLive } from '../../pages/bots/api'
import type { Team, TeamLive } from '../../pages/bots/types'
import { absTime, modelShort, relTime, teamStatusMeta, usd } from '../../pages/bots/format'
import { usePoll } from './usePoll'

export const TEAM_POLL_MS = 5000

/* LIVE TEAM GRID: one tile per team thread the bot is steering, polled
 * every 5s while the page is visible. Needs-you tiles sort first. On a
 * Phase 1 backend (no team/live route) it falls back to the static team
 * list from the bot detail. */

export function sortTeam(team: TeamLive[]): TeamLive[] {
  return team.slice().sort((a, b) => {
    const r = teamStatusMeta(a.status).rank - teamStatusMeta(b.status).rank
    if (r) return r
    return (Date.parse(b.last_activity_at ?? '') || 0) - (Date.parse(a.last_activity_at ?? '') || 0)
  })
}

function fromStatic(t: Team): TeamLive {
  return {
    task: t.task, title: t.title, model: t.model, status: t.status,
    last_excerpt: t.last_decision, last_activity_at: t.updated_at, cost_usd: null, decisions: 0,
  }
}

export function TeamGrid({
  slug, botName, fallback = [], onLive,
}: {
  slug: string
  botName: string
  /** The bot detail's static team list, used when team/live is missing. */
  fallback?: Team[]
  onLive?: (team: TeamLive[]) => void
}) {
  const fetcher = useCallback((s: AbortSignal) => getTeamLive(slug, s), [slug])
  const { value, missing, error } = usePoll(`team:${slug}`, fetcher, TEAM_POLL_MS)
  useEffect(() => { if (value && onLive) onLive(value.team) }, [value, onLive])

  const team = value ? value.team : missing ? fallback.map(fromStatic) : null
  const counts = (team ?? []).reduce<Record<string, number>>((acc, t) => { acc[t.status] = (acc[t.status] ?? 0) + 1; return acc }, {})
  const needYou = (counts.waiting_you ?? 0)
  const running = (counts.running ?? 0)

  return (
    <section aria-labelledby="team-h" className="rounded-card border border-line bg-surface p-4 shadow-soft" data-testid="team-grid">
      <style>{TICK_CSS}</style>
      <div className="flex items-baseline justify-between gap-3">
        <h2 id="team-h" className="text-[15px] font-semibold text-ink">Its team right now</h2>
        <span className="flex items-center gap-1.5 text-2xs text-ink-muted">
          {!missing && (
            <span aria-hidden className="relative flex size-1.5">
              <span className="absolute inline-flex size-full animate-ping rounded-full bg-teal opacity-60 motion-reduce:hidden" />
              <span className="relative inline-flex size-1.5 rounded-full bg-teal" />
            </span>
          )}
          {team && team.length > 0
            ? [running ? `${running} running` : null, needYou ? `${needYou} need you` : null, !running && !needYou ? `${team.length} threads` : null].filter(Boolean).join(', ')
            : missing ? '' : 'Live'}
        </span>
      </div>
      {error && <p className="mt-1 text-2xs text-amber-deep">Live view paused: {error}</p>}
      {team == null ? (
        <div className="mt-3 grid grid-cols-1 gap-2 min-[360px]:grid-cols-2" aria-hidden>
          {[0, 1].map(i => <div key={i} className="h-28 animate-pulse rounded-card bg-bubble" />)}
        </div>
      ) : team.length === 0 ? (
        <p className="mt-2 text-[13px] text-ink-muted" data-testid="team-empty">
          No team threads yet. When {botName} needs work done it spawns a thread for it, answers its questions within the plan, and checks the result. Each one shows up here as a live tile.
        </p>
      ) : (
        <ul className="mt-3 grid grid-cols-1 gap-2 min-[360px]:grid-cols-2">
          {sortTeam(team).map(t => <TeamTile key={t.task} t={t} />)}
        </ul>
      )}
    </section>
  )
}

export function TeamTile({ t }: { t: TeamLive }) {
  const meta = teamStatusMeta(t.status)
  return (
    <li>
      <Link
        to={`/tasks/${t.task}`}
        data-testid={`team-tile-${t.task}`}
        data-status={t.status}
        className={clsx(
          'flex h-full min-h-[7.5rem] flex-col rounded-card border p-2.5 text-left transition-colors hover:bg-bubble/50',
          meta.rank <= 1 ? 'border-orange' : meta.rank === 2 ? 'border-red' : 'border-line',
        )}
      >
        <span className="flex items-center gap-1.5">
          <span aria-hidden className="relative flex size-2 shrink-0">
            {meta.pulse && <span className="absolute inline-flex size-full animate-ping rounded-full bg-blue opacity-50 motion-reduce:hidden" />}
            <span className={clsx('relative inline-flex size-2 rounded-full', meta.dot)} />
          </span>
          <span className="truncate text-[11px] font-semibold uppercase tracking-wide text-ink-soft" data-testid="tile-status">{meta.label}</span>
        </span>
        <span className="mt-1 line-clamp-2 text-[13px] font-semibold leading-snug text-ink">
          <span className="text-ink-muted">#{t.task}</span> {t.title}
        </span>
        {t.last_excerpt && (
          <span key={t.last_excerpt} className="bot-tick mt-1 line-clamp-2 text-[12px] leading-snug text-ink-soft" data-testid="tile-excerpt">
            {t.last_excerpt}
          </span>
        )}
        <span className="mt-auto flex flex-wrap items-center gap-x-2 pt-1.5 text-[11px] text-ink-muted tnum">
          {t.model && (
            <span className="rounded-pill bg-bubble px-1.5 text-[10px] font-medium leading-4 text-ink-soft">{modelShort(t.model)}</span>
          )}
          {t.last_activity_at && <span title={absTime(t.last_activity_at)}>{relTime(t.last_activity_at)}</span>}
          {t.cost_usd != null && <span>{usd(t.cost_usd)}</span>}
          {t.decisions > 0 && <span>{t.decisions} decision{t.decisions === 1 ? '' : 's'}</span>}
        </span>
      </Link>
    </li>
  )
}

const TICK_CSS = `@keyframes botTick{from{opacity:0;transform:translateY(3px)}to{opacity:1;transform:none}}
.bot-tick{animation:botTick .35s ease-out}
@media (prefers-reduced-motion:reduce){.bot-tick{animation:none}}`
