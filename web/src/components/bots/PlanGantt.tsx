import clsx from 'clsx'
import type { Arc } from '../../pages/bots/types'
import { kindLabel } from '../../pages/bots/format'

/* The campaign arc as a Gantt: one row per phase, bars placed on a shared
 * date axis with month ticks (week ticks for a short plan) and a today
 * line. An arc still waiting on your OK is drawn as an outline with a
 * diamond. Arcs without dates list underneath. Phase 2.1: an optional plan
 * WINDOW is shaded across every row, and dated plan items sit on their own
 * "Milestones" row. */

export type GanttWindow = { label: string; start: string; end: string }
export type GanttMilestone = { date: string | null; title: string }

const DAY = 86_400_000

function t(iso: string | null): number | null {
  if (!iso) return null
  const v = Date.parse(iso)
  return Number.isFinite(v) ? v : null
}

function utcDay(v: number): string {
  return new Date(v).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' })
}

const STATE_FILL: Record<string, string> = {
  done: 'bg-green', active: 'bg-teal', running: 'bg-teal', planned: 'bg-blue',
}

export function PlanGantt({
  arcs, now = Date.now(), window: win = null, milestones = [], emptyText,
}: {
  arcs: Arc[]
  now?: number
  window?: GanttWindow | null
  milestones?: GanttMilestone[]
  emptyText?: string
}) {
  const dated = arcs
    .map(a => ({ a, s: t(a.start), e: t(a.end) }))
    .filter((x): x is { a: Arc; s: number; e: number } => x.s != null && x.e != null && x.e >= x.s)
    .sort((x, y) => x.s - y.s)
  const undated = arcs.filter(a => !dated.some(d => d.a.id === a.id))

  const ws = t(win?.start ?? null)
  const we = t(win?.end ?? null)
  const band = ws != null && we != null && we >= ws ? { s: ws, e: we } : null
  const stones = milestones
    .map(m => ({ m, at: t(m.date) }))
    .filter((x): x is { m: GanttMilestone; at: number } => x.at != null)

  if (arcs.length === 0 && !band && stones.length === 0) {
    return <p className="text-[13px] text-ink-muted" data-testid="plan-empty">{emptyText ?? 'No arc planned yet. The quarterly round drafts one for your sign-off.'}</p>
  }

  const starts = [...dated.map(d => d.s), ...(band ? [band.s] : []), ...stones.map(x => x.at)]
  const ends = [...dated.map(d => d.e), ...(band ? [band.e] : []), ...stones.map(x => x.at)]
  const min = starts.length ? Math.min(...starts) : now
  const max = ends.length ? Math.max(...ends) + DAY : now + DAY
  const span = Math.max(DAY, max - min)
  const pct = (v: number) => `${((v - min) / span) * 100}%`

  // Month ticks inside the range; for a plan under ten weeks, Monday ticks
  // (UTC, since plan dates are calendar dates) say more.
  const ticks: { at: number; label: string }[] = []
  if (span <= 70 * DAY) {
    const d0 = new Date(min)
    let at = Date.UTC(d0.getUTCFullYear(), d0.getUTCMonth(), d0.getUTCDate())
    while (new Date(at).getUTCDay() !== 1) at += DAY
    for (; at < max; at += 7 * DAY) {
      if (at - min < DAY / 2) continue
      ticks.push({ at, label: new Date(at).toLocaleString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' }) })
    }
  } else {
    const d0 = new Date(min)
    for (let d = new Date(d0.getFullYear(), d0.getMonth() + 1, 1); d.getTime() < max; d = new Date(d.getFullYear(), d.getMonth() + 1, 1)) {
      ticks.push({ at: d.getTime(), label: d.toLocaleString(undefined, { month: 'short' }) })
    }
  }
  const showToday = now >= min && now <= max
  const bandEl = band && (
    <span aria-hidden data-gantt-window="" className="absolute inset-y-0 bg-amber/20"
      style={{ left: pct(band.s), width: `calc(${pct(band.e + DAY)} - ${pct(band.s)})` }} />
  )
  const anyRows = dated.length > 0 || stones.length > 0 || !!band

  return (
    <div data-testid="plan-gantt">
      {anyRows && (
        <div className="relative">
          <div className="relative ml-[38%] h-5 text-[10px] text-ink-muted" aria-hidden>
            {ticks.map(k => (
              <span key={k.at} className="absolute top-0 -translate-x-1/2" style={{ left: pct(k.at) }}>{k.label}</span>
            ))}
          </div>
          <ul className="space-y-1.5">
            {dated.map(({ a, s, e }) => (
              <li key={a.id} className="flex items-center gap-2" data-testid={`arc-${a.id}`}>
                <span className="w-[38%] shrink-0 truncate text-[12px] font-medium text-ink" title={a.phase}>{a.phase}</span>
                <span className="relative h-6 flex-1 overflow-hidden rounded bg-bubble/60">
                  {bandEl}
                  {ticks.map(k => <span key={k.at} aria-hidden className="absolute inset-y-0 w-px bg-line" style={{ left: pct(k.at) }} />)}
                  {showToday && <span aria-hidden className="absolute -inset-y-0.5 z-10 w-0.5 rounded bg-orange" style={{ left: pct(now) }} />}
                  <span
                    className={clsx(
                      'absolute inset-y-1 flex items-center justify-end rounded-sm pr-0.5',
                      a.approved ? (STATE_FILL[a.state] ?? 'bg-purple') : 'border border-dashed border-purple bg-purple-soft',
                    )}
                    style={{ left: pct(s), width: `max(6px, calc(${pct(e + DAY)} - ${pct(s)}))` }}
                    title={`${a.phase}: ${utcDay(s)} to ${utcDay(e)}, ${kindLabel(a.state)}${a.approved ? '' : ', needs your OK'}`}
                  >
                    {!a.approved && <span aria-hidden className="text-[9px] leading-none text-purple-deep">◆</span>}
                  </span>
                </span>
              </li>
            ))}
            {band && dated.length === 0 && (
              <li className="flex items-center gap-2" data-testid="gantt-window-row">
                <span className="w-[38%] shrink-0 truncate text-[12px] font-medium text-ink">{win?.label || 'This plan'}</span>
                <span className="relative h-6 flex-1 overflow-hidden rounded bg-bubble/60">
                  {bandEl}
                  {ticks.map(k => <span key={k.at} aria-hidden className="absolute inset-y-0 w-px bg-line" style={{ left: pct(k.at) }} />)}
                </span>
              </li>
            )}
            {stones.length > 0 && (
              <li className="flex items-center gap-2" data-testid="gantt-milestones">
                <span className="w-[38%] shrink-0 truncate text-[12px] font-medium text-ink">Milestones</span>
                <span className="relative h-6 flex-1 overflow-hidden rounded bg-bubble/60">
                  {bandEl}
                  {ticks.map(k => <span key={k.at} aria-hidden className="absolute inset-y-0 w-px bg-line" style={{ left: pct(k.at) }} />)}
                  {stones.map(({ m, at }, i) => (
                    <span key={i} data-testid="gantt-milestone" title={`${utcDay(at)}: ${m.title}`}
                      className="absolute top-1/2 -translate-x-1/2 -translate-y-1/2 text-[11px] leading-none text-orange-deep"
                      style={{ left: pct(at + DAY / 2) }}>◆</span>
                  ))}
                </span>
              </li>
            )}
          </ul>
          <p className="mt-2 flex flex-wrap gap-x-3 text-[11px] text-ink-muted">
{dated.length > 0 && (<>
            <span><span aria-hidden className="mr-1 inline-block h-2 w-3 rounded-sm bg-teal align-middle" />approved</span>
            <span><span aria-hidden className="mr-1 inline-block h-2 w-3 rounded-sm border border-dashed border-purple bg-purple-soft align-middle" />needs your OK</span>
            </>)}
            {band && <span><span aria-hidden className="mr-1 inline-block h-2 w-3 rounded-sm bg-amber/20 align-middle ring-1 ring-inset ring-amber/40" />{win?.label || 'this plan'}</span>}
            {stones.length > 0 && <span><span aria-hidden className="mr-1 text-orange-deep">◆</span>milestone</span>}
            {showToday && <span><span aria-hidden className="mr-1 inline-block h-2 w-0.5 bg-orange align-middle" />today</span>}
          </p>
        </div>
      )}
      {undated.length > 0 && (
        <ul className="mt-2 divide-y divide-line text-[13px]">
          {undated.map(a => (
            <li key={a.id} className="flex items-center justify-between gap-2 py-2">
              <span className="font-medium text-ink">{a.phase}</span>
              <span className="text-2xs text-ink-muted">{kindLabel(a.state)}{a.approved ? '' : ', needs your OK'}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
