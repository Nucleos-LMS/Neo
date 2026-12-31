import { useEffect, useMemo, useState } from 'react'
import clsx from 'clsx'
import { CaretDown, Lightning } from '@phosphor-icons/react'
import { AccentButton } from '../ui'
import { runRound } from '../../pages/bots/api'
import { ROUND_KINDS, type Autonomy, type BotDetail, type RoundSummary } from '../../pages/bots/types'
import { absTime, asList, asText, kindLabel, relTime, usd } from '../../pages/bots/format'
import { GradeChip, SpendBar } from '../../pages/bots/parts'
import type { BotController } from '../../pages/bots/useBot'
import { EditableText } from './EditableText'
import { ListEditor } from './ListEditor'

/* The bot page's sections, shared by /bots/:slug and the Team / Rounds /
 * Charter tabs of a bot's home thread. */

/** Run a round by hand, the spend meter and the next scheduled round. */
export function RunRoundPanel({ ctl, onStarted }: { ctl: BotController; onStarted?: (r: RoundSummary) => void }) {
  const { data, anyLive, setData } = ctl
  const [kind, setKind] = useState('weekly_plan')
  const [starting, setStarting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // A bot's rhythm kinds are free-form (bots.py _KIND_RX) and each bot
  // picks its own (e.g. "morning_scan"), so the generic ROUND_KINDS list
  // is only a fallback for a bot with no rhythms yet; the real options are
  // this bot's own rhythms, or /rounds 400s with "no '<kind>' rhythm."
  const kindOptions = useMemo(() => {
    const seen = new Set<string>()
    const opts: { value: string; label: string }[] = []
    for (const r of data?.rhythms ?? []) {
      if (seen.has(r.kind)) continue
      seen.add(r.kind)
      opts.push({ value: r.kind, label: kindLabel(r.kind) })
    }
    return opts.length ? opts : ROUND_KINDS
  }, [data?.rhythms])
  useEffect(() => {
    if (kindOptions.length && !kindOptions.some(o => o.value === kind)) {
      setKind(kindOptions.some(o => o.value === 'weekly_plan') ? 'weekly_plan' : kindOptions[0].value)
    }
  }, [kindOptions, kind])
  if (!data) return null
  const bot = data.bot
  const slug = bot.slug

  async function start() {
    if (starting) return
    setStarting(true)
    setError(null)
    try {
      const r = await runRound(slug, kind)
      setData(d => (d ? { ...d, rounds: [r.round, ...d.rounds.filter(x => x.id !== r.round.id)].slice(0, 20) } : d))
      onStarted?.(r.round)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not start the round.')
    } finally {
      setStarting(false)
    }
  }

  return (
    <section aria-label="Run a round" className="rounded-card border border-line bg-surface p-4 shadow-soft">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
        <label className="flex flex-col gap-1 text-2xs font-medium text-ink-muted sm:w-56">
          Round kind
          <select value={kind} onChange={e => setKind(e.target.value)}
            className="h-11 rounded-card border border-line bg-paper px-3 text-[15px] text-ink">
            {kindOptions.map(k => <option key={k.value} value={k.value}>{k.label}</option>)}
          </select>
        </label>
        <AccentButton accent="echo-deep" size="lg" shape="card" onClick={start} disabled={starting || anyLive} className="h-12 w-full sm:flex-1">
          <Lightning size={18} weight="fill" />
          {starting ? 'Starting…' : anyLive ? 'Round in progress…' : 'Run round now'}
        </AccentButton>
      </div>
      <div className="mt-3">
        <SpendBar spend={bot.spend_week_usd} cap={bot.weekly_cap_usd} />
      </div>
      {bot.next_round_at && (
        <p className="mt-2 text-2xs text-ink-muted" title={absTime(bot.next_round_at)}>
          Next scheduled round {relTime(bot.next_round_at)}
        </p>
      )}
      {error && <p role="alert" className="mt-2 text-[13px] text-red-deep">{error}</p>}
    </section>
  )
}

export function RoundRow({ round, onOpen }: { round: RoundSummary; onOpen: () => void }) {
  return (
    <li>
      <button type="button" onClick={onOpen} data-testid={`round-${round.id}`} className="flex w-full items-center gap-3 py-2.5 text-left">
        <span className="min-w-0 flex-1">
          <span className="block text-[14px] font-medium text-ink">#{round.id} {kindLabel(round.kind)}</span>
          <span className="block text-2xs text-ink-muted tnum" title={absTime(round.started_at)}>
            {[round.model, relTime(round.started_at), round.cost_usd != null ? usd(round.cost_usd) : null].filter(Boolean).join(' · ')}
          </span>
        </span>
        <GradeChip round={round} />
      </button>
    </li>
  )
}

/** Auto / Ask segmented toggle. Auto: the bot answers its team itself. */
export function AutonomyToggle({
  value, onChange, compact = false,
}: {
  value: Autonomy
  onChange: (v: Autonomy) => void
  compact?: boolean
}) {
  return (
    <div role="radiogroup" aria-label="Autonomy" className="inline-flex shrink-0 rounded-pill bg-bubble p-0.5" data-testid="autonomy">
      {(['auto', 'ask'] as const).map(v => (
        <button
          key={v}
          type="button"
          role="radio"
          aria-checked={value === v}
          title={v === 'auto' ? 'Answers its team threads within the plan' : 'Asks you before answering'}
          onClick={() => value !== v && onChange(v)}
          className={clsx(
            'rounded-pill font-medium',
            compact ? 'h-7 px-2.5 text-[12px]' : 'h-8 px-3 text-[13px]',
            value === v ? 'bg-ink text-canvas' : 'text-ink-soft',
          )}
        >
          {v === 'auto' ? 'Auto' : 'Ask'}
        </button>
      ))}
    </div>
  )
}

const SKIP_KEYS = new Set(['name', 'job', 'persona', 'rules', 'skills', 'rhythms', 'weekly_budget_usd', 'weekly_cap_usd'])

function validCap(v: string): string | null {
  const n = Number(v.replace(/^\$/, ''))
  if (!Number.isFinite(n) || n <= 0) return 'Enter a dollar amount above zero, like 25.'
  if (n > 1000) return 'That cap is over $1,000 a week. Enter a smaller amount.'
  return null
}

/** The editable charter. Collapsible on the bot page, open in the thread tab. */
export function CharterEditor({
  data, save, collapsible = true, withIdentity = false,
}: {
  data: BotDetail
  save: BotController['save']
  collapsible?: boolean
  withIdentity?: boolean
}) {
  const [open, setOpen] = useState(!collapsible)
  const charter = data.charter ?? {}
  const others = Object.entries(charter).filter(([k, v]) => !SKIP_KEYS.has(k) && v != null && v !== '')
  const body = (
    <div id="charter-body" className={clsx(collapsible && 'border-t border-line px-4 pb-4 pt-3')}>
      <dl className="space-y-4">
        {withIdentity && (
          <>
            <Field label="Name">
              <EditableText label="Name" value={data.bot.name} className="text-[14px] font-medium text-ink"
                validate={v => (v ? null : 'The bot needs a name.')} onSave={v => save({ name: v })} />
            </Field>
            <Field label="Job">
              <EditableText label="Job" value={data.bot.job} multiline className="text-[13px] text-ink"
                validate={v => (v ? null : 'Describe the job in a sentence.')} onSave={v => save({ job: v })} />
            </Field>
          </>
        )}
        <Field label="Persona">
          <EditableText label="Persona" value={asText(charter.persona)} multiline className="text-[13px] text-ink"
            placeholder="How it thinks and talks" onSave={v => save({ persona: v })} />
        </Field>
        <Field label="Rules">
          <ListEditor noun="rule" items={asList(charter.rules)} onSave={v => save({ rules: v })} empty="No rules yet." testId="rules-editor" />
        </Field>
        <Field label="Skills">
          <ListEditor noun="skill" items={asList(charter.skills)} onSave={v => save({ skills: v })} empty="No skills listed." testId="skills-editor" />
        </Field>
        <Field label="Weekly cap">
          <EditableText label="Weekly cap" numeric value={String(data.bot.weekly_cap_usd)} display={`${usd(data.bot.weekly_cap_usd)} a week`}
            className="text-[13px] text-ink" validate={validCap}
            onSave={v => save({ weekly_cap_usd: Number(v.replace(/^\$/, '')) })} testId="cap-edit" />
          <p className="mt-0.5 text-[11px] text-ink-muted">At the cap the bot pauses itself and tells you.</p>
        </Field>
        {others.map(([k, v]) => (
          <Field key={k} label={kindLabel(k)}>
            <span className="text-[13px] text-ink"><CharterValue value={v} /></span>
          </Field>
        ))}
      </dl>
    </div>
  )
  if (!collapsible) return body
  return (
    <section className="rounded-card border border-line bg-surface shadow-soft">
      <button type="button" onClick={() => setOpen(o => !o)} aria-expanded={open} aria-controls="charter-body"
        className="flex w-full items-center justify-between gap-3 p-4 text-left">
        <h2 className="text-[15px] font-semibold text-ink">Charter</h2>
        <CaretDown size={14} weight="bold" className={clsx('text-ink-muted transition-transform', open && 'rotate-180')} />
      </button>
      {open && body}
    </section>
  )
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <dt className="text-2xs font-medium uppercase tracking-wide text-ink-muted">{label}</dt>
      <dd className="mt-1">{children}</dd>
    </div>
  )
}

function CharterValue({ value }: { value: unknown }): React.ReactElement {
  if (Array.isArray(value)) {
    return <ul className="list-disc space-y-0.5 pl-4">{value.map((v, i) => <li key={i}><CharterValue value={v} /></li>)}</ul>
  }
  if (value && typeof value === 'object') {
    return (
      <dl className="space-y-1">
        {Object.entries(value as Record<string, unknown>).map(([k, v]) => (
          <div key={k}><dt className="inline font-medium">{kindLabel(k)}: </dt><dd className="inline"><CharterValue value={v} /></dd></div>
        ))}
      </dl>
    )
  }
  return <span className="whitespace-pre-wrap">{String(value)}</span>
}
