import clsx from 'clsx'
import { StatePill } from '../../components/ui'
import type { BotState, RoundSummary } from './types'
import { roundChip, roundTone, spendRatio, usd } from './format'

/* The small shared pieces of the Bots pages. */

const AVATAR_FILLS = [
  'bg-orange text-on-orange',
  'bg-teal text-on-teal',
  'bg-purple text-on-purple',
  'bg-blue text-on-blue',
  'bg-green text-on-green',
]

function hashIndex(s: string, n: number): number {
  let h = 0
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0
  return h % n
}

export function BotAvatar({ slug, name, size = 'md' }: { slug: string; name: string; size?: 'md' | 'lg' }) {
  return (
    <span
      aria-hidden
      className={clsx(
        'grid shrink-0 place-items-center rounded-xl font-semibold',
        size === 'lg' ? 'size-12 text-[22px]' : 'size-10 text-[18px]',
        AVATAR_FILLS[hashIndex(slug, AVATAR_FILLS.length)],
      )}
    >
      {(name.trim()[0] ?? '?').toUpperCase()}
    </span>
  )
}

export function BotStatePill({ state }: { state: BotState }) {
  return (
    <StatePill tone={state === 'active' ? 'green' : 'neutral'} data-testid="bot-state">
      <span aria-hidden className={clsx('size-1.5 rounded-full', state === 'active' ? 'bg-green' : 'bg-ink-muted')} />
      {state === 'active' ? 'Active' : 'Paused'}
    </StatePill>
  )
}

export function GradeChip({ round }: { round: RoundSummary }) {
  return (
    <StatePill tone={roundTone(round)} uppercase={false} data-testid="grade-chip">
      {roundChip(round)}
    </StatePill>
  )
}

/** Spend this week against the weekly cap. Turns amber at 80%, red at 100%. */
export function SpendBar({ spend, cap }: { spend: number; cap: number }) {
  const r = spendRatio(spend, cap)
  const pct = Math.round(r * 100)
  return (
    <div>
      <div className="flex items-baseline justify-between text-[13px]">
        <span className="text-ink-muted">Spend this week</span>
        <span className="font-medium text-ink tnum">
          {usd(spend)} <span className="text-ink-muted">/ {usd(cap)}</span>
        </span>
      </div>
      <div
        role="meter"
        aria-label="Spend this week"
        aria-valuemin={0}
        aria-valuemax={cap}
        aria-valuenow={spend}
        aria-valuetext={`${usd(spend)} of ${usd(cap)}`}
        className="mt-1.5 h-1.5 overflow-hidden rounded-pill bg-bubble"
      >
        <div
          className={clsx('h-full rounded-pill', r >= 1 ? 'bg-red' : r >= 0.8 ? 'bg-amber' : 'bg-teal')}
          style={{ width: `${pct}%` }}
        />
      </div>
    </div>
  )
}

export function LabsBadge({ className }: { className?: string }) {
  return (
    <span className={clsx('rounded-pill bg-purple-soft px-1.5 text-[9px] font-semibold uppercase leading-4 tracking-wider text-purple-deep', className)}>
      Labs
    </span>
  )
}

/** A titled section card with an optional clean empty state. */
export function Section({
  title, aside, empty, children, id,
}: {
  title: string
  aside?: React.ReactNode
  empty?: string | false
  children?: React.ReactNode
  id?: string
}) {
  return (
    <section aria-labelledby={id} className="rounded-card border border-line bg-surface p-4 shadow-soft">
      <div className="flex items-baseline justify-between gap-3">
        <h2 id={id} className="text-[15px] font-semibold text-ink">{title}</h2>
        {aside && <span className="text-2xs text-ink-muted">{aside}</span>}
      </div>
      {empty ? <p className="mt-2 text-[13px] text-ink-muted">{empty}</p> : <div className="mt-3">{children}</div>}
    </section>
  )
}
