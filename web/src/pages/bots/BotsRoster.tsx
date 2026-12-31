import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { Plus, Robot } from '@phosphor-icons/react'
import { TopBar, TOP_BAR_PRIMARY_PILL } from '../../components/TopBar'
import { useRefreshHandler } from '../../lib/refresh'
import { listBots } from './api'
import type { BotSummary } from './types'
import { absTime, relTime } from './format'
import { BotAvatar, BotStatePill, GradeChip, LabsBadge, SpendBar } from './parts'

/* /bots: one card per bot. Mobile first: a single column at 390px, two
 * columns from sm, three from lg. Copy rules: no em or en dashes. */

export function BotsRoster() {
  const [bots, setBots] = useState<BotSummary[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  const onData = useCallback((r: { bots: BotSummary[] }) => { setBots(r.bots ?? []); setError(null) }, [])
  const onError = useCallback((e: unknown) => {
    if ((e as { name?: string }).name === 'AbortError') return
    setError(e instanceof Error ? e.message : 'Could not load bots.')
  }, [])
  const load = useCallback((signal?: AbortSignal) => listBots(signal).then(onData, onError), [onData, onError])

  useEffect(() => {
    const ac = new AbortController()
    listBots(ac.signal).then(onData, onError)
    return () => ac.abort()
  }, [onData, onError])
  useRefreshHandler(() => load())

  return (
    <main className="min-h-app bg-canvas text-ink">
      <TopBar
        title="Bots"
        busy={bots == null && !error}
        actions={
          <Link to="/bots/new" data-testid="create-bot" aria-label="Create bot" className={TOP_BAR_PRIMARY_PILL}>
            <Plus size={14} weight="bold" /> <span className="hidden sm:inline">Create bot</span>
          </Link>
        }
      />
      <div className="mx-auto max-w-[64rem] px-4 pb-16 pt-5 sm:px-8">
        <div className="flex items-center gap-2">
          <h2 className="text-[22px] font-semibold text-ink">Your bots</h2>
          <LabsBadge />
        </div>
        <p className="mt-1 text-[13px] text-ink-muted">
          Standing teammates. Each owns a job, keeps its own memory, and runs on its own rhythm.
        </p>

        {error ? (
          <div role="alert" className="mt-8 text-center">
            <p className="text-[15px] font-medium text-ink">Couldn't load bots</p>
            <p className="mt-1 text-[13px] text-ink-muted">{error}</p>
          </div>
        ) : bots == null ? (
          <p className="mt-8 text-center text-[13px] text-ink-muted">Loading bots…</p>
        ) : bots.length === 0 ? (
          <div className="mt-8 rounded-card border border-dashed border-line p-8 text-center">
            <Robot size={28} className="mx-auto text-ink-muted" />
            <p className="mt-2 text-[15px] font-medium text-ink">No bots yet</p>
            <p className="mt-1 text-[13px] text-ink-muted">When a bot is hired it shows up here.</p>
            <Link to="/bots/new" className="mt-3 inline-flex h-10 items-center gap-1 rounded-full bg-ink px-4 text-[13px] font-semibold text-canvas">
              <Plus size={14} weight="bold" /> Create bot
            </Link>
          </div>
        ) : (
          <ul className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {bots.map(b => (
              <li key={b.slug}>
                <BotCard bot={b} />
              </li>
            ))}
            <li>
              <Link to="/bots/new" data-testid="create-bot-card"
                className="grid h-full min-h-[10rem] place-items-center rounded-card border border-dashed border-line p-4 text-center text-ink-muted transition hover:border-ink-muted hover:text-ink">
                <span>
                  <Plus size={22} className="mx-auto" />
                  <span className="mt-1 block text-[14px] font-medium">Create a bot</span>
                  <span className="mt-0.5 block text-[12px]">Describe the job in chat. Neo drafts the rest.</span>
                </span>
              </Link>
            </li>
          </ul>
        )}
      </div>
    </main>
  )
}

export function BotCard({ bot }: { bot: BotSummary }) {
  const waiting = bot.waiting_on_you
  return (
    <Link
      to={`/bots/${encodeURIComponent(bot.slug)}`}
      data-testid={`bot-card-${bot.slug}`}
      className="block rounded-card border border-line bg-surface p-4 shadow-soft transition hover:border-ink-muted"
    >
      <div className="flex items-start gap-3">
        <BotAvatar slug={bot.slug} name={bot.name} />
        <div className="min-w-0 flex-1">
          <div className="flex items-center justify-between gap-2">
            <h2 className="truncate text-[16px] font-semibold text-ink">{bot.name}</h2>
            <BotStatePill state={bot.state} />
          </div>
          <p className="mt-0.5 line-clamp-2 text-[13px] text-ink-soft">{bot.job}</p>
        </div>
      </div>

      {waiting > 0 ? (
        <p className="mt-3 rounded-card border border-orange bg-orange-soft px-3 py-2 text-[13px] text-orange-deep">
          <span className="font-semibold">Waiting on you:</span> {waiting} {waiting === 1 ? 'item' : 'items'}
        </p>
      ) : (
        <p className="mt-3 rounded-card bg-green-soft px-3 py-2 text-[13px] text-green-deep">Nothing waiting on you.</p>
      )}

      <dl className="mt-3 divide-y divide-line text-[13px]">
        <div className="flex items-center justify-between gap-3 py-2">
          <dt className="text-ink-muted">Next round</dt>
          <dd className="font-medium text-ink" title={absTime(bot.next_round_at)}>
            {bot.state === 'paused' ? 'Paused' : bot.next_round_at ? relTime(bot.next_round_at) : 'Not scheduled'}
          </dd>
        </div>
        <div className="flex items-center justify-between gap-3 py-2">
          <dt className="text-ink-muted">Last round</dt>
          <dd>{bot.last_round ? <GradeChip round={bot.last_round} /> : <span className="text-ink-muted">None yet</span>}</dd>
        </div>
      </dl>
      <div className="mt-2">
        <SpendBar spend={bot.spend_week_usd} cap={bot.weekly_cap_usd} />
      </div>
    </Link>
  )
}
