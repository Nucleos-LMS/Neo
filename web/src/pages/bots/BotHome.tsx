import { useRef, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { CaretLeft, Pause, Play } from '@phosphor-icons/react'
import clsx from 'clsx'
import { TopBar, TOP_BAR_LEAD_LINK, TOP_BAR_SECONDARY_PILL } from '../../components/TopBar'
import { StatePill } from '../../components/ui'
import { setBotPaused } from './api'
import { BotAvatar, BotStatePill, LabsBadge, Section } from './parts'
import { RoundSheet } from './RoundSheet'
import { useBot } from './useBot'
import { EditableText } from '../../components/bots/EditableText'
import { TeamGrid } from '../../components/bots/TeamGrid'
import { DecidedFeed } from '../../components/bots/DecidedFeed'
import { RhythmList } from '../../components/bots/RhythmEditor'
import { MemoryList } from '../../components/bots/MemoryList'
import { PlanGantt } from '../../components/bots/PlanGantt'
import { AutonomyToggle, CharterEditor, RoundRow, RunRoundPanel } from '../../components/bots/BotSections'
import { asText } from './format'
import { PlanCard } from '../../components/bots/PlanCard'

/* /bots/:slug: the bot's home. Everything on it is editable (Avery:
 * "all these fields should be editable"); the live team grid
 * and the "decided for you" feed sit high, because they are what changes. */

export function BotHome() {
  const { slug = '' } = useParams()
  const ctl = useBot(slug)
  const { data, error, setData, anyLive } = ctl
  const [toggling, setToggling] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)
  const [openRound, setOpenRound] = useState<number | null>(null)
  const [teamKey, setTeamKey] = useState(0)
  const planRef = useRef<HTMLElement>(null)

  function goToPlan() {
    const el = planRef.current
    if (!el) return
    el.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
    el.focus({ preventScroll: true })
  }

  async function togglePause() {
    if (!data || toggling) return
    setToggling(true)
    setActionError(null)
    try {
      const r = await setBotPaused(slug, data.bot.state === 'active')
      setData(d => (d ? { ...d, bot: r.bot } : d))
    } catch (e) {
      setActionError(e instanceof Error ? e.message : 'Could not change the bot state.')
    } finally {
      setToggling(false)
    }
  }

  async function setAutonomy(v: 'auto' | 'ask') {
    setActionError(null)
    const err = await ctl.save({ autonomy: v })
    if (err) setActionError(err)
  }

  const bot = data?.bot
  return (
    <main className="min-h-app bg-canvas text-ink">
      <TopBar
        title={bot?.name ?? 'Bot'}
        busy={!data && !error}
        lead={
          // Desktop only: on a phone the in-page "Bots / name" crumb is the
          // way back, and the bar has no room for a fourth tab plus a lead.
          <Link to="/bots" aria-label="Back to bots" className={clsx(TOP_BAR_LEAD_LINK, 'hidden sm:grid')}>
            <CaretLeft size={16} weight="bold" />
          </Link>
        }
      />
      <div className="mx-auto max-w-[64rem] px-4 pb-16 pt-4 sm:px-8">
        {error ? (
          <div role="alert" className="mt-8 text-center">
            <p className="text-[15px] font-medium text-ink">Couldn't load this bot</p>
            <p className="mt-1 text-[13px] text-ink-muted">{error}</p>
            <Link to="/bots" className="mt-3 inline-block text-[13px] font-medium text-blue-deep underline">All bots</Link>
          </div>
        ) : !data || !bot ? (
          <p className="mt-8 text-center text-[13px] text-ink-muted">Loading…</p>
        ) : (
          <div className="space-y-4">
            <header>
              <p className="text-2xs text-ink-muted">
                <Link to="/bots" className="hover:underline">Bots</Link> / {bot.name}
              </p>
              <div className="mt-1 flex items-start gap-3">
                <BotAvatar slug={bot.slug} name={bot.name} size="lg" />
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="text-[22px] font-semibold leading-tight text-ink">
                      <EditableText label="Name" value={bot.name} validate={v => (v ? null : 'The bot needs a name.')}
                        onSave={v => ctl.save({ name: v })} testId="edit-name" />
                    </h2>
                    <BotStatePill state={bot.state} />
                    <LabsBadge />
                  </div>
                  <EditableText label="Job" value={bot.job || asText(data.charter.job)} multiline
                    className="mt-0.5 text-[13px] text-ink-soft" validate={v => (v ? null : 'Describe the job in a sentence.')}
                    onSave={v => ctl.save({ job: v })} testId="edit-job" />
                </div>
              </div>
              <div className="mt-3 flex flex-wrap items-center gap-2">
                <button type="button" onClick={togglePause} disabled={toggling} className={clsx(TOP_BAR_SECONDARY_PILL, '!h-9 !w-auto px-3')}>
                  {bot.state === 'active' ? <Pause size={13} weight="bold" /> : <Play size={13} weight="bold" />}
                  {bot.state === 'active' ? 'Pause' : 'Resume'}
                </button>
                {bot.home_task != null && (
                  <Link to={`/tasks/${bot.home_task}`} className={clsx(TOP_BAR_SECONDARY_PILL, '!h-9 !w-auto px-3')}>
                    Home thread #{bot.home_task}
                  </Link>
                )}
                {bot.autonomy && <AutonomyToggle value={bot.autonomy} onChange={v => void setAutonomy(v)} />}
                {bot.waiting_on_you > 0 && (data.plan?.status === 'awaiting_signoff' ? (
                  <button type="button" onClick={goToPlan} data-testid="waiting-chip" aria-label={`${bot.waiting_on_you} waiting on you: go to the plan`}>
                    <StatePill tone="orange" uppercase={false} size="md">{bot.waiting_on_you} waiting on you</StatePill>
                  </button>
                ) : (
                  <StatePill tone="orange" uppercase={false} size="md">{bot.waiting_on_you} waiting on you</StatePill>
                ))}
              </div>
              {actionError && <p role="alert" className="mt-2 text-[13px] text-red-deep">{actionError}</p>}
            </header>

            <PlanCard ref={planRef} slug={slug} plan={data.plan} tz={asText(data.charter.tz) || undefined}
              latestRoundId={data.rounds[0]?.id ?? null} busy={anyLive}
              onChanged={() => void ctl.load()}
              onApproved={() => { setTeamKey(k => k + 1); void ctl.load() }} />

            <RunRoundPanel ctl={ctl} />

            <TeamGrid key={teamKey} slug={slug} botName={bot.name} fallback={data.team} />

            <DecidedFeed slug={slug} />

            <Section title="Rounds" id="rounds-h" aside={anyLive ? 'Updating live' : undefined}
              empty={data.rounds.length === 0 && 'No rounds yet. Run one above to get a graded plan back.'}>
              <ul className="divide-y divide-line">
                {data.rounds.map(r => <RoundRow key={r.id} round={r} onOpen={() => setOpenRound(r.id)} />)}
              </ul>
            </Section>

            <Section title="Rhythm" id="rhythm-h" aside="Tap to edit">
              <RhythmList rhythms={data.rhythms} ops={ctl} defaultTz={asText(data.charter.tz) || undefined} />
            </Section>

            <CharterEditor data={data} save={ctl.save} />

            <Section title="What it has learned" id="memory-h">
              <MemoryList memory={data.memory} onSave={ctl.saveMemory} onDelete={ctl.removeMemory} />
            </Section>

            {/* The plan card shows the arc when there is a plan; this keeps the
                approved arc visible on a page whose plan is null or older. */}
            {!data.plan && (
              <Section title="Campaign arc" id="arc-h">
                <PlanGantt arcs={data.arcs} />
              </Section>
            )}
          </div>
        )}
      </div>
      {openRound != null && <RoundSheet slug={slug} roundId={openRound} onClose={() => setOpenRound(null)} />}
    </main>
  )
}
