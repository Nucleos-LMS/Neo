import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import clsx from 'clsx'
import { Lightning, Pause, Play, Robot } from '@phosphor-icons/react'
import { getBotByTask, patchBot, runRound, setBotPaused } from '../../pages/bots/api'
import { labsBotsEnabled } from '../../pages/bots/labs'
import { ROUND_KINDS, type Autonomy, type BotByTask, type BotSummary, type WaitingItem } from '../../pages/bots/types'
import { absTime, relTime, spendRatio, usd, asText } from '../../pages/bots/format'
import { BotAvatar, Section } from '../../pages/bots/parts'
import { RoundSheet } from '../../pages/bots/RoundSheet'
import { useBot } from '../../pages/bots/useBot'
import { TeamGrid } from './TeamGrid'
import { DecidedFeed } from './DecidedFeed'
import { RhythmList } from './RhythmEditor'
import { MemoryList } from './MemoryList'
import { PlanCard } from './PlanCard'
import { PlanGantt } from './PlanGantt'
import { PROMPT_ANCHOR, PROMPT_CHIP_CSS, rewriteBotMessages, type BodyMsg } from './planText'
import { AutonomyToggle, CharterEditor, RoundRow, RunRoundPanel } from './BotSections'
import { type OwnerFlags } from '../../lib/legacyNames'

/* BOT-THREAD MODE. A task that GET /api/bots/by-task/{n} resolves to is a
 * bot's thread, and should never look like a normal one (Avery:
 * "when you're chatting in a bot thread it should look different").
 *
 *   role "home": a bot header band (avatar, name, state, spend, next round,
 *                Run round / Pause / Auto-Ask), a sub-nav Chat | Team |
 *                Rounds | Plan | Charter, and a tinted backdrop.
 *   role "team": a slim "Managed by <bot> bot" banner.
 *   both:        the bot's own posts render as a distinct "bot" bubble.
 *
 * FAIL CLOSED: labs off, a 404, any error, or a malformed body = a normal
 * thread. The chat page only spreads what useBotThread returns. */

export type BotTab = 'chat' | 'team' | 'rounds' | 'plan' | 'charter'
export const BOT_TABS: { key: BotTab; label: string }[] = [
  { key: 'chat', label: 'Chat' },
  { key: 'team', label: 'Team' },
  { key: 'rounds', label: 'Rounds' },
  { key: 'plan', label: 'Plan' },
  { key: 'charter', label: 'Charter' },
]

const cache = new Map<string, BotByTask | null>()

/** Tests only. */
export function resetBotThreadCache(): void { cache.clear() }

function valid(r: unknown): r is BotByTask {
  const x = r as BotByTask | null
  return !!x && !!x.bot && typeof x.bot.slug === 'string' && (x.role === 'home' || x.role === 'team')
}

export function useBotForTask(taskNumber: string | number | undefined) {
  const key = taskNumber == null ? '' : String(taskNumber)
  const [info, setInfo] = useState<BotByTask | null>(() => (key ? cache.get(key) ?? null : null))
  useEffect(() => {
    setInfo(key ? cache.get(key) ?? null : null)
    if (!key || !/^\d+$/.test(key)) return
    let alive = true
    const ac = new AbortController()
    labsBotsEnabled()
      .then(on => (on ? getBotByTask(key, ac.signal) : null))
      .then(r => {
        const v = valid(r) ? r : null
        cache.set(key, v)
        if (alive) setInfo(v)
      })
      .catch(e => {
        if ((e as { name?: string })?.name === 'AbortError') return
        cache.set(key, null)
        if (alive) setInfo(null)
      })
    return () => { alive = false; ac.abort() }
  }, [key])
  const setBot = useCallback((fn: (b: BotSummary) => BotSummary) => {
    setInfo(i => {
      if (!i) return i
      const next = { ...i, bot: fn(i.bot) }
      cache.set(key, next)
      return next
    })
  }, [key])
  return { info, setBot }
}

export function useBotThread(taskNumber: string | number | undefined) {
  const { info, setBot } = useBotForTask(taskNumber)
  const [tab, setTab] = useState<BotTab>('chat')
  useEffect(() => { setTab('chat') }, [taskNumber])
  // Expanded prompts belong to one thread; another thread starts closed.
  const threadKey = taskNumber == null ? '' : String(taskNumber)
  const [open, setOpen] = useState<{ key: string; ids: ReadonlySet<string> }>(() => ({ key: threadKey, ids: new Set() }))
  const expanded = useMemo(() => (open.key === threadKey ? open.ids : new Set<string>()), [open, threadKey])
  // Tapping the prompt chip toggles it. The Markdown link opens a new tab
  // by default, so catch the click first (capture) and keep it in-page.
  useEffect(() => {
    if (!info) return
    const onClick = (e: MouseEvent) => {
      const a = (e.target as Element | null)?.closest?.(`a[href^="${PROMPT_ANCHOR}"]`)
      if (!a) return
      e.preventDefault()
      e.stopPropagation()
      const id = decodeURIComponent((a.getAttribute('href') ?? '').slice(PROMPT_ANCHOR.length))
      setOpen(prev => {
        const next = new Set(prev.key === threadKey ? prev.ids : [])
        if (next.has(id)) next.delete(id)
        else next.add(id)
        return { key: threadKey, ids: next }
      })
    }
    document.addEventListener('click', onClick, true)
    return () => document.removeEventListener('click', onClick, true)
  }, [info, threadKey])
  const rewrite = useCallback(<T extends BodyMsg>(messages: T[]) => rewriteBotMessages(info, messages, expanded), [info, expanded])
  const home = info?.role === 'home'
  const team = info?.role === 'team'
  const activeTab: BotTab = home ? tab : 'chat'
  return {
    info,
    tab: activeTab,
    setTab,
    hideChat: activeTab !== 'chat',
    header: home ? (
      <BotHomeBand info={info!} setBot={setBot} tab={activeTab} setTab={setTab} />
    ) : team ? (
      <ManagedByBanner bot={info!.bot} />
    ) : null,
    panel: home && activeTab !== 'chat' ? <BotThreadPanel slug={info!.bot.slug} tab={activeTab} /> : null,
    backdrop: home ? <BotTint /> : null,
    /** Map the chat's messages through this before rendering them. */
    rewrite,
  }
}

/** Purple wash behind a bot's home thread: sticky, zero-height, below every bubble. */
function BotTint() {
  return (
    <div aria-hidden data-bot-tint="" className="pointer-events-none sticky top-0 -z-10 h-0">
      <style>{PROMPT_CHIP_CSS}</style>
      <div
        className="h-screen w-full"
        style={{
          background:
            'linear-gradient(180deg, color-mix(in srgb, var(--color-purple) 16%, transparent) 0%, color-mix(in srgb, var(--color-purple) 6%, transparent) 45%, transparent 100%)',
        }}
      />
    </div>
  )
}

export function ManagedByBanner({ bot }: { bot: BotSummary }) {
  return (
    <div data-bot-banner="" className="border-b border-line bg-purple-soft px-4 py-1.5 sm:px-8">
      <Link to={`/bots/${encodeURIComponent(bot.slug)}`}
        className="mx-auto flex max-w-[50rem] items-center gap-1.5 text-[12px] font-medium text-purple-deep hover:underline">
        <Robot size={13} weight="fill" aria-hidden />
        <span className="truncate">Managed by {bot.name} bot</span>
        {bot.autonomy === 'auto' && <span className="ml-auto shrink-0 font-normal opacity-80">answers on its own</span>}
      </Link>
    </div>
  )
}

function BotHomeBand({
  info, setBot, tab, setTab,
}: {
  info: BotByTask
  setBot: (fn: (b: BotSummary) => BotSummary) => void
  tab: BotTab
  setTab: (t: BotTab) => void
}) {
  const bot = info.bot
  const [busy, setBusy] = useState(false)
  const [menu, setMenu] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  const ratio = spendRatio(bot.spend_week_usd, bot.weekly_cap_usd)

  useEffect(() => {
    if (!menu) return
    const onDown = (e: MouseEvent) => { if (!menuRef.current?.contains(e.target as Node)) setMenu(false) }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [menu])

  async function pause() {
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      const r = await setBotPaused(bot.slug, bot.state === 'active')
      setBot(b => ({ ...b, ...r.bot }))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not change the bot state.')
    } finally {
      setBusy(false)
    }
  }

  async function autonomy(v: Autonomy) {
    const prev = bot.autonomy
    setError(null)
    setBot(b => ({ ...b, autonomy: v }))
    try {
      const r = await patchBot(bot.slug, { autonomy: v })
      setBot(b => ({ ...b, ...r.bot }))
    } catch (e) {
      setBot(b => ({ ...b, autonomy: prev }))
      setError(e instanceof Error ? e.message : 'Could not change autonomy.')
    }
  }

  async function run(kind: string) {
    setMenu(false)
    setError(null)
    try {
      await runRound(bot.slug, kind)
      setTab('rounds')
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not start the round.')
    }
  }

  const iconBtn = 'grid size-9 shrink-0 place-items-center rounded-full bg-surface/70 text-ink ring-1 ring-inset ring-line hover:bg-bubble disabled:opacity-50'

  return (
    <div data-bot-band="" className="border-b border-purple px-4 pb-1.5 pt-2 sm:px-8"
      style={{ background: 'color-mix(in srgb, var(--color-purple) 10%, transparent)' }}>
      <div className="mx-auto max-w-[50rem]">
        <div className="flex items-center gap-2">
          <Link to={`/bots/${encodeURIComponent(bot.slug)}`} aria-label={`Open ${bot.name} bot`} className="shrink-0">
            <BotAvatar slug={bot.slug} name={bot.name} />
          </Link>
          <div className="min-w-0 flex-1">
            <p className="flex min-w-0 items-center gap-1.5 text-[15px] font-semibold leading-tight text-ink">
              <span className="truncate" data-testid="bot-band-name">{bot.name}</span>
              <span className="shrink-0 rounded-pill bg-purple-soft px-1.5 text-[9px] font-semibold uppercase leading-4 tracking-wider text-purple-deep">Bot</span>
            </p>
            <p className="mt-0.5 flex items-center gap-1 text-[11px] font-medium text-ink-soft">
              <span aria-hidden className={clsx('size-1.5 shrink-0 rounded-full', bot.state === 'active' ? 'bg-green' : 'bg-ink-muted')} />
              <span data-testid="bot-band-state">{bot.state === 'active' ? 'Active' : 'Paused'}</span>
            </p>
          </div>
          <div className="relative" ref={menuRef}>
            <button type="button" aria-label="Run round" aria-haspopup="menu" aria-expanded={menu} onClick={() => setMenu(m => !m)} className={iconBtn}>
              <Lightning size={15} weight="fill" />
            </button>
            {menu && (
              <div role="menu" className="absolute right-0 top-10 z-40 w-44 rounded-card border border-line bg-surface p-1 shadow-lift">
                {ROUND_KINDS.map(k => (
                  <button key={k.value} type="button" role="menuitem" onClick={() => void run(k.value)}
                    className="block w-full rounded-md px-3 py-2 text-left text-[13px] text-ink hover:bg-bubble">
                    Run {k.label.toLowerCase()}
                  </button>
                ))}
              </div>
            )}
          </div>
          <button type="button" onClick={() => void pause()} disabled={busy}
            aria-label={bot.state === 'active' ? 'Pause bot' : 'Resume bot'} className={iconBtn}>
            {bot.state === 'active' ? <Pause size={15} weight="bold" /> : <Play size={15} weight="bold" />}
          </button>
          {bot.autonomy && <AutonomyToggle compact value={bot.autonomy} onChange={v => void autonomy(v)} />}
        </div>
        <p className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px] text-ink-muted tnum">
          <span
            role="meter" aria-label="Spend this week" aria-valuemin={0} aria-valuemax={bot.weekly_cap_usd}
            aria-valuenow={bot.spend_week_usd} aria-valuetext={`${usd(bot.spend_week_usd)} of ${usd(bot.weekly_cap_usd)}`}
            className="inline-flex items-center gap-1.5"
          >
            <span className="inline-block h-1.5 w-16 overflow-hidden rounded-pill bg-bubble">
              <span className={clsx('block h-full', ratio >= 1 ? 'bg-red' : ratio >= 0.8 ? 'bg-amber' : 'bg-teal')} style={{ width: `${Math.round(ratio * 100)}%` }} />
            </span>
            {usd(bot.spend_week_usd)} of {usd(bot.weekly_cap_usd)} this week
          </span>
          {bot.next_round_at && <span title={absTime(bot.next_round_at)}>next round {relTime(bot.next_round_at)}</span>}
          {bot.waiting_on_you > 0 && <WaitingPill bot={bot} setTab={setTab} />}
        </p>
        {error && <p role="alert" className="mt-1 text-[12px] text-red-deep">{error}</p>}
        <nav aria-label="Bot thread" className="-mx-1 mt-2 flex gap-1 overflow-x-auto px-1">
          {BOT_TABS.map(t => (
            <button
              key={t.key}
              type="button"
              aria-current={tab === t.key ? 'page' : undefined}
              onClick={() => setTab(t.key)}
              data-testid={`bot-tab-${t.key}`}
              className={clsx(
                'h-8 flex-1 shrink-0 rounded-pill px-3 text-[13px] font-medium',
                tab === t.key ? 'bg-purple text-on-purple' : 'text-ink-soft hover:bg-bubble',
              )}
            >
              {t.label}
            </button>
          ))}
        </nav>
      </div>
    </div>
  )
}

/** Only well-formed items: a malformed entry is dropped, never rendered. */
export function waitingItems(bot: BotSummary): WaitingItem[] {
  const raw = (bot as { waiting_items?: unknown }).waiting_items
  if (!Array.isArray(raw)) return []
  return raw.filter((i): i is WaitingItem => {
    const x = i as Partial<{ kind: string; task: unknown; round_id: unknown }> | null
    if (!x) return false
    if (x.kind === 'thread') return typeof x.task === 'number' && Number.isFinite(x.task)
    return x.kind === 'plan'
  })
}

/** "N waiting on you": opens a list of links to what waits (team threads
 *  that need a human, and the Plan tab when the newest plan awaits sign-off).
 *  An older backend sends no items; the pill then just opens the Plan tab. */
function WaitingPill({ bot, setTab }: { bot: BotSummary; setTab: (t: BotTab) => void }) {
  const items = waitingItems(bot)
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLSpanElement>(null)
  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => { if (!ref.current?.contains(e.target as Node)) setOpen(false) }
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false) }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => { document.removeEventListener('mousedown', onDown); document.removeEventListener('keydown', onKey) }
  }, [open])
  const pill = 'font-semibold text-orange-deep underline decoration-orange/40 underline-offset-2'
  if (items.length === 0) {
    return (
      <button type="button" onClick={() => setTab('plan')} data-testid="band-waiting" className={pill}>
        {bot.waiting_on_you} waiting on you
      </button>
    )
  }
  const row = 'flex w-full items-center gap-2 rounded-md px-3 py-2 text-left text-[13px] text-ink hover:bg-bubble'
  return (
    <span className="relative" ref={ref}>
      <button type="button" onClick={() => setOpen(o => !o)} data-testid="band-waiting"
        aria-haspopup="true" aria-expanded={open} className={pill}>
        {bot.waiting_on_you} waiting on you
      </button>
      {open && (
        <span role="group" aria-label="Waiting on you" data-testid="band-waiting-list"
          className="absolute left-0 top-6 z-40 block w-72 max-w-[80vw] rounded-card border border-line bg-surface p-1 shadow-lift">
          {items.map(i => i.kind === 'plan' ? (
            <button key={`plan-${i.round_id}`} type="button" data-testid="waiting-plan"
              onClick={() => { setOpen(false); setTab('plan') }} className={row}>
              <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-orange" />
              <span className="min-w-0 flex-1 truncate">{i.title || 'Plan awaiting your sign-off'}</span>
              <span className="shrink-0 text-[11px] text-ink-muted">Plan</span>
            </button>
          ) : (
            <Link key={`t-${i.task}`} to={`/tasks/${i.task}`} data-testid={`waiting-task-${i.task}`}
              onClick={() => setOpen(false)} className={row}>
              <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-orange" />
              <span className="min-w-0 flex-1 truncate">{i.title || `Thread #${i.task}`}</span>
              <span className="shrink-0 text-[11px] text-ink-muted tnum">#{i.task}</span>
            </Link>
          ))}
        </span>
      )}
    </span>
  )
}

/** The non-chat tabs: the bot page's sections, inside the thread. */
export function BotThreadPanel({ slug, tab }: { slug: string; tab: Exclude<BotTab, 'chat'> }) {
  const ctl = useBot(slug)
  const { data, error, anyLive } = ctl
  const [openRound, setOpenRound] = useState<number | null>(null)
  return (
    <div data-bot-panel={tab} className="mx-auto w-full max-w-[50rem] flex-1 space-y-4 px-4 pb-24 pt-4 sm:px-8">
      {error ? (
        <p role="alert" className="text-center text-[13px] text-red-deep">{error}</p>
      ) : !data ? (
        <p className="text-center text-[13px] text-ink-muted">Loading…</p>
      ) : tab === 'team' ? (
        <>
          <TeamGrid slug={slug} botName={data.bot.name} fallback={data.team} />
          <DecidedFeed slug={slug} />
        </>
      ) : tab === 'rounds' ? (
        <>
          <RunRoundPanel ctl={ctl} />
          <Section title="Rounds" id="t-rounds-h" aside={anyLive ? 'Updating live' : undefined}
            empty={data.rounds.length === 0 && 'No rounds yet. Run one above to get a graded plan back.'}>
            <ul className="divide-y divide-line">
              {data.rounds.map(r => <RoundRow key={r.id} round={r} onOpen={() => setOpenRound(r.id)} />)}
            </ul>
          </Section>
          <Section title="Rhythm" id="t-rhythm-h" aside="Tap to edit">
            <RhythmList rhythms={data.rhythms} ops={ctl} defaultTz={asText(data.charter.tz) || undefined} />
          </Section>
        </>
      ) : tab === 'plan' ? (
        <PlanTab ctl={ctl} slug={slug} />
      ) : (
        <>
          <section className="rounded-card border border-line bg-surface p-4 shadow-soft">
            <h2 className="mb-3 text-[15px] font-semibold text-ink">Charter</h2>
            <CharterEditor data={data} save={ctl.save} collapsible={false} withIdentity />
          </section>
          <Section title="What it has learned" id="t-memory-h">
            <MemoryList memory={data.memory} onSave={ctl.saveMemory} onDelete={ctl.removeMemory} />
          </Section>
        </>
      )}
      {openRound != null && <RoundSheet slug={slug} roundId={openRound} onClose={() => setOpenRound(null)} />}
    </div>
  )
}

/** The Plan tab: the plan card is the whole tab, focused when it waits on you. */
function PlanTab({ ctl, slug }: { ctl: ReturnType<typeof useBot>; slug: string }) {
  const { data, anyLive } = ctl
  const ref = useRef<HTMLElement>(null)
  const awaiting = data?.plan?.status === 'awaiting_signoff'
  useEffect(() => {
    if (!awaiting) return
    // The card is already the top of the tab; scrolling would tuck its
    // title under the sticky bot band. Focus only, for keyboard and readers.
    ref.current?.focus({ preventScroll: true })
  }, [awaiting])
  if (!data) return null
  return (
    <>
      <PlanCard ref={ref} slug={slug} plan={data.plan} tz={asText(data.charter.tz) || undefined}
        latestRoundId={data.rounds[0]?.id ?? null} busy={anyLive}
        onChanged={() => void ctl.load()} onApproved={() => void ctl.load()} />
      {!data.plan && (
        <Section title="Campaign arc" id="t-arc-h">
          <PlanGantt arcs={data.arcs} />
        </Section>
      )}
    </>
  )
}

type MsgLike = { id: number | string; source?: string; author_task?: number | null } & OwnerFlags

/** Which messages are the bot's own posts: source "bot", or an
 *  agent-to-agent post from the bot's home thread. */
export function botMessageIds(info: BotByTask | null, messages: MsgLike[]): string[] {
  if (!info) return []
  const home = info.bot.home_task
  return messages
    .filter(m => m.source === 'bot' || (home != null && m.author_task === home && info.role === 'team'))
    .map(m => String(m.id))
}

function cssId(id: string): string {
  // An attribute VALUE inside double quotes: drop quotes, backslashes and newlines
  // (message ids are numbers or slugs, so nothing real is lost).
  return id.replace(/["\\\n]/g, '')
}

/* The bot's posts as a distinct bubble: a purple rail, a soft purple wash
 * and a "Bot: <name>" label. Styled from outside by the message's data-mid
 * (MessageList wraps every block in one), so the shared bubble components
 * stay untouched. */
export function BotBubbleMarks({ info, messages }: { info: BotByTask | null; messages: MsgLike[] }) {
  const ids = useMemo(() => botMessageIds(info, messages), [info, messages])
  if (!info || ids.length === 0) return null
  const sel = ids.map(id => `[data-mid="${cssId(id)}"]`).join(',')
  const label = `Bot: ${info.bot.name}`.replace(/["\\]/g, '')
  const css = `${sel}{position:relative;margin-inline:0.5rem;padding:1.4rem 0 0.4rem;border-radius:1rem;border-left:3px solid var(--color-purple);background:color-mix(in srgb,var(--color-purple) 9%,transparent)}
${ids.map(id => `[data-mid="${cssId(id)}"]::before`).join(',')}{content:"${label}";position:absolute;top:0.3rem;left:0.9rem;font-size:10px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;color:var(--color-purple-deep)}`
  return <style data-bot-bubbles={ids.length}>{css}</style>
}
