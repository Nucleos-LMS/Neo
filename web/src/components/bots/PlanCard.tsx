import { forwardRef, useEffect, useState } from 'react'
import clsx from 'clsx'
import { CheckCircle, Lightning, NotePencil } from '@phosphor-icons/react'
import { AccentButton, StatePill, type PillTone } from '../ui'
import { Markdown } from '../Markdown'
import { approvePlan, getRound, requestPlanChanges, runRound } from '../../pages/bots/api'
import type { Arc, Plan, PlanStatus } from '../../pages/bots/types'
import { kindLabel, modelShort } from '../../pages/bots/format'
import { PlanGantt } from './PlanGantt'
import { Sheet } from './Sheet'
import { DictationTextarea } from '../DictationTextarea'
import { dateKey, dayLabel, rangeLabel, stripBotFences } from './planText'

/* THE PLAN, the hero of a bot's page (Avery: "it's just not
 * showing any of it, like where the actual plan is"). The arc, the dated
 * week, the team it will start and the numbered asks, with the sign-off
 * buttons right on it. Contract: swarm3 COMMON.md section C/D.
 *
 *   plan === undefined  the backend predates plans: show the latest
 *                       round's output (fences hidden), no buttons.
 *   plan === null       no plan yet: an empty state that starts one.
 */

const PLAN_CARD_ID = 'bot-plan'
const NOTE_MAX = 2000

const STATUS: Record<string, { label: string; tone: PillTone }> = {
  awaiting_signoff: { label: 'Waiting for your sign-off', tone: 'amber' },
  approved: { label: 'Approved', tone: 'green' },
  changes_requested: { label: 'Changes requested', tone: 'orange' },
  superseded: { label: 'Superseded', tone: 'neutral' },
  proposed: { label: 'Proposed', tone: 'blue' },
  blocked: { label: 'Blocked', tone: 'red' },
}

function planStatusMeta(status: PlanStatus | string): { label: string; tone: PillTone } {
  return STATUS[status] ?? { label: kindLabel(status || 'proposed'), tone: 'neutral' }
}

const MODEL_TONE: Record<string, PillTone> = { Haiku: 'teal', Sonnet: 'blue', Opus: 'purple', Fable: 'orange' }

export function ModelChip({ model }: { model: string }) {
  const label = modelShort(model) || 'Model'
  return (
    <StatePill tone={MODEL_TONE[label] ?? 'neutral'} uppercase={false} data-testid="model-chip">{label}</StatePill>
  )
}

function errText(e: unknown, fallback: string): string {
  return e instanceof Error && e.message ? e.message : fallback
}

type Props = {
  slug: string
  plan: Plan | null | undefined
  /** The bot's timezone (charter.tz), for labels of timestamped dates. */
  tz?: string
  /** Newest round id, for the older-backend fallback. */
  latestRoundId?: number | null
  /** A round is queued or running (disables "Plan this week now"). */
  busy?: boolean
  /** Reload the bot (after approve, changes, or a new round). */
  onChanged?: () => void
  /** Approval went through: refresh the team grid. */
  onApproved?: () => void
}

export const PlanCard = forwardRef<HTMLElement, Props>(function PlanCard(
  { slug, plan: planProp, tz, latestRoundId, busy, onChanged, onApproved },
  ref,
) {
  // Local copy for optimistic flips; a new plan from the server replaces it.
  const [plan, setPlan] = useState(planProp)
  const [seen, setSeen] = useState(planProp)
  if (planProp !== seen) {
    setSeen(planProp)
    setPlan(planProp)
  }
  const [acting, setActing] = useState<null | 'approve' | 'changes' | 'start'>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [sheet, setSheet] = useState(false)
  const [note, setNote] = useState('')

  const frame = (children: React.ReactNode, extra?: string) => (
    <section ref={ref} id={PLAN_CARD_ID} tabIndex={-1} aria-labelledby="plan-card-h" data-testid="plan-card"
      className={clsx('scroll-mt-20 rounded-card border bg-surface p-4 shadow-soft outline-none focus-visible:ring-2 focus-visible:ring-amber', extra ?? 'border-line')}>
      {children}
    </section>
  )

  async function startPlan() {
    if (acting) return
    setActing('start')
    setError(null)
    try {
      await runRound(slug, 'weekly_plan')
      setNotice('Started a weekly plan round. The plan lands here when it is graded.')
      onChanged?.()
    } catch (e) {
      setError(errText(e, 'Could not start the round.'))
    } finally {
      setActing(null)
    }
  }

  if (plan === undefined) return <LegacyPlan slug={slug} roundId={latestRoundId ?? null} frame={frame} />

  if (plan === null) {
    return frame(
      <div data-testid="plan-empty-state">
        <h2 id="plan-card-h" className="text-[17px] font-semibold text-ink">No plan yet</h2>
        <p className="mt-1 text-[13px] text-ink-soft">
          A weekly plan round drafts the arc, the dated week and the team it wants to start. You approve it here before anything runs.
        </p>
        {notice && <p className="mt-2 text-[13px] text-blue-deep" aria-live="polite">{notice}</p>}
        {error && <p role="alert" className="mt-2 text-[13px] text-red-deep">{error}</p>}
        <AccentButton accent="echo-deep" size="lg" shape="card" className="mt-3 h-12 w-full sm:w-auto sm:px-5"
          onClick={() => void startPlan()} disabled={!!acting || busy}>
          <Lightning size={18} weight="fill" />
          {acting === 'start' ? 'Starting…' : busy ? 'Round in progress…' : 'Plan this week now'}
        </AccentButton>
      </div>,
    )
  }

  const p = plan
  const meta = planStatusMeta(p.status)
  const awaiting = p.status === 'awaiting_signoff'
  const structured = p.items.length > 0 || p.phases.length > 0
  const items = p.items.slice().sort((a, b) => dateKey(a.date) - dateKey(b.date))
  const arcs: Arc[] = p.phases.map((ph, i) => ({
    id: `p${i}`, phase: ph.phase, start: ph.start, end: ph.end, state: ph.approved ? 'active' : 'planned', approved: ph.approved,
  }))

  async function approve() {
    if (acting) return
    const prev = p
    setActing('approve')
    setError(null)
    setNotice(null)
    setPlan({ ...p, status: 'approved' })
    try {
      const r = await approvePlan(slug, p.round_id)
      const next = r?.plan && typeof r.plan === 'object' ? { ...r.plan, status: r.plan.status || 'approved' } : { ...p, status: 'approved' }
      setPlan(next)
      const n = Array.isArray(r?.results) ? r.results.length : p.threads.length
      setNotice(n ? `Approved. Started ${n === 1 ? '1 thread' : `${n} threads`}; they appear in the team below.` : 'Approved.')
      onApproved?.()
    } catch (e) {
      setPlan(prev)
      setError(errText(e, 'Could not approve the plan.'))
    } finally {
      setActing(null)
    }
  }

  async function sendChanges() {
    const text = note.trim()
    if (!text || text.length > NOTE_MAX || acting) return
    const prev = p
    setActing('changes')
    setError(null)
    try {
      const r = await requestPlanChanges(slug, p.round_id, text)
      setPlan({ ...p, status: 'changes_requested' })
      setSheet(false)
      setNote('')
      setNotice(`Sent. The bot is redrafting the plan${r?.round_id ? ` in round #${r.round_id}` : ''}.`)
      onChanged?.()
    } catch (e) {
      setPlan(prev)
      setError(errText(e, 'Could not send your changes.'))
    } finally {
      setActing(null)
    }
  }

  return frame(
    <>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-2xs font-medium uppercase tracking-wider text-ink-muted">
          {kindLabel(p.kind)}{p.window ? ` · ${p.window.label}` : ''}
        </p>
        <StatePill tone={meta.tone} uppercase={false} size="md" data-testid="plan-status">
          {meta.tone === 'green' ? <CheckCircle size={13} weight="fill" aria-hidden /> : <span aria-hidden className={clsx('size-1.5 rounded-full', awaiting ? 'bg-amber' : 'bg-current opacity-60')} />}
          {meta.label}
        </StatePill>
      </div>

      <h2 id="plan-card-h" className="mt-2 text-[21px] font-semibold leading-tight text-ink" data-testid="plan-arc-title">
        {p.arc?.title || (p.window?.label ? `Plan for ${p.window.label}` : 'This plan')}
      </h2>
      {p.arc?.summary && <p className="mt-1 text-[14px] leading-relaxed text-ink-soft">{p.arc.summary}</p>}
      {p.window && (
        <p className="mt-1 text-2xs font-medium text-ink-muted tnum" data-testid="plan-window">{rangeLabel(p.window.start, p.window.end, tz)}</p>
      )}

      {p.state_of_play && structured && (
        <div className="mt-3 border-l-2 border-amber pl-3">
          <h3 className="text-2xs font-semibold uppercase tracking-wider text-ink-muted">Where it stands</h3>
          <p className="mt-0.5 text-[13px] leading-relaxed text-ink">{p.state_of_play}</p>
        </div>
      )}

      {structured ? (
        <>
          <div className="mt-4">
            <PlanGantt arcs={arcs} window={p.window} milestones={items} />
          </div>
          {items.length > 0 && (
            <div className="mt-4">
              <h3 className="text-[14px] font-semibold text-ink">{p.window?.label ? `This week: ${p.window.label}` : 'This week'}</h3>
              <ol className="mt-1.5 divide-y divide-line" data-testid="plan-items">
                {items.map((it, i) => (
                  <li key={i} className="flex gap-3 py-2" data-testid="plan-item">
                    <span className="w-[4.75rem] shrink-0 text-[12px] font-semibold text-ink tnum" data-testid="plan-item-date">
                      {dayLabel(it.date, tz) || 'Unscheduled'}
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block text-[13px] font-medium text-ink">{it.title}</span>
                      {it.detail && <span className="block text-[12px] leading-snug text-ink-soft">{it.detail}</span>}
                      {it.thread && <span className="mt-0.5 block text-2xs text-purple-deep">Thread: {it.thread}</span>}
                    </span>
                  </li>
                ))}
              </ol>
            </div>
          )}
        </>
      ) : (
        <div className="mt-3 text-[14px] text-ink" data-testid="plan-markdown">
          <Markdown text={stripBotFences(p.output_md)} />
        </div>
      )}

      {structured && p.threads.length > 0 && (
        <div className="mt-4">
          <h3 className="text-[14px] font-semibold text-ink">Team it will start</h3>
          <ul className="mt-1.5 space-y-2" data-testid="plan-threads">
            {p.threads.map((th, i) => (
              <li key={i} className="rounded-card border border-line px-3 py-2" data-testid="plan-thread">
                <div className="flex items-start justify-between gap-2">
                  <span className="text-[13px] font-medium text-ink">{th.title}</span>
                  <ModelChip model={th.model} />
                </div>
                {th.brief && <p className="mt-0.5 text-[12px] leading-snug text-ink-soft">{th.brief}</p>}
              </li>
            ))}
          </ul>
        </div>
      )}

      {structured && p.asks.length > 0 && (
        <div className="mt-4">
          <h3 className="text-[14px] font-semibold text-ink">{awaiting ? 'What you are approving' : 'What was asked'}</h3>
          <ol className="mt-1.5 space-y-1.5" data-testid="plan-asks">
            {p.asks.map((a, i) => (
              <li key={i} className="flex gap-2 text-[13px] leading-snug text-ink" data-testid="plan-ask">
                <span className="grid size-5 shrink-0 place-items-center rounded-full bg-yellow-soft text-[11px] font-semibold text-amber-deep tnum">{i + 1}</span>
                <span className="min-w-0 pt-px">{a}</span>
              </li>
            ))}
          </ol>
        </div>
      )}

      {notice && <p className="mt-3 text-[13px] text-green-deep" aria-live="polite" data-testid="plan-notice">{notice}</p>}
      {error && <p role="alert" className="mt-3 text-[13px] text-red-deep">{error}</p>}

      {awaiting && (
        <div className="mt-4 flex flex-col gap-2 sm:flex-row">
          <AccentButton accent="green" size="lg" shape="card" className="h-12 w-full sm:flex-1"
            onClick={() => void approve()} disabled={!!acting}>
            <CheckCircle size={18} weight="fill" />
            {acting === 'approve' ? 'Approving…' : 'Approve and start'}
          </AccentButton>
          <button type="button" onClick={() => { setError(null); setSheet(true) }} disabled={!!acting}
            className="flex h-12 w-full items-center justify-center gap-2 rounded-card border border-line bg-surface text-[15px] font-semibold text-ink hover:bg-bubble disabled:opacity-50 sm:flex-1">
            <NotePencil size={18} weight="bold" />
            Ask for changes
          </button>
        </div>
      )}
      {awaiting && p.held_actions === 0 && p.threads.length === 0 && (
        <p className="mt-2 text-2xs text-ink-muted">This plan starts no threads on its own; approving records your sign-off.</p>
      )}

      {sheet && (
        <Sheet title="Ask for changes" labelId="plan-changes-title" onClose={() => setSheet(false)}
          footer={
            <AccentButton accent="echo-deep" size="lg" shape="card" className="h-12 w-full"
              onClick={() => void sendChanges()} disabled={!note.trim() || note.length > NOTE_MAX || !!acting}>
              {acting === 'changes' ? 'Sending…' : 'Send to the bot'}
            </AccentButton>
          }>
          <label className="block text-[13px] font-medium text-ink" htmlFor="plan-changes-note">What should change?</label>
          <p className="mt-0.5 text-2xs text-ink-muted">The bot redrafts the plan with your note and asks again.</p>
          <DictationTextarea id="plan-changes-note" value={note} onChange={setNote} rows={6}
            boxClassName="mt-2" micLabel="Dictate your changes"
            placeholder="For example: skip the pitch draft this week and start with two posts." />
          <p className={clsx('mt-1 text-right text-2xs tnum', note.length > NOTE_MAX ? 'text-red-deep' : 'text-ink-muted')}>
            {note.length}/{NOTE_MAX}
          </p>
          {error && <p role="alert" className="mt-1 text-[13px] text-red-deep">{error}</p>}
        </Sheet>
      )}
    </>,
    awaiting ? 'border-amber' : undefined,
  )
})

/** Older backend (no `plan` field): the newest round's output, fences hidden. */
function LegacyPlan({ slug, roundId, frame }: {
  slug: string
  roundId: number | null
  frame: (c: React.ReactNode, extra?: string) => React.ReactElement
}) {
  const [md, setMd] = useState<string | null>(null)
  const [kind, setKind] = useState<string | null>(null)
  useEffect(() => {
    if (roundId == null) return
    const ac = new AbortController()
    getRound(slug, roundId, ac.signal).then(
      r => { setMd(r.round.output_md ?? ''); setKind(r.round.kind) },
      () => { /* the rounds list below still has it */ },
    )
    return () => ac.abort()
  }, [slug, roundId])
  if (roundId == null || md == null || !md.trim()) return null
  return frame(
    <>
      <p className="text-2xs font-medium uppercase tracking-wider text-ink-muted">{kind ? kindLabel(kind) : 'Latest round'}</p>
      <h2 id="plan-card-h" className="mt-1 text-[17px] font-semibold text-ink">Latest plan (round #{roundId})</h2>
      <div className="mt-2 text-[14px] text-ink" data-testid="plan-markdown">
        <Markdown text={stripBotFences(md)} />
      </div>
    </>,
  )
}
