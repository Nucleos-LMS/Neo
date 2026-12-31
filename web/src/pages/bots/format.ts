import type { PillTone } from '../../components/ui'
import type { RoundState, RoundSummary } from './types'

export function usd(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return '$0.00'
  return `$${n.toFixed(2)}`
}

/** "in 3h", "2d ago", "now". Absolute dates are in the title attribute. */
export function relTime(iso: string | null | undefined, now: number = Date.now()): string {
  if (!iso) return ''
  const t = Date.parse(iso)
  if (!Number.isFinite(t)) return ''
  const diff = t - now
  const abs = Math.abs(diff)
  const min = 60_000, hr = 60 * min, day = 24 * hr
  let s: string
  if (abs < min) return 'now'
  else if (abs < hr) s = `${Math.round(abs / min)}m`
  else if (abs < day) s = `${Math.round(abs / hr)}h`
  else s = `${Math.round(abs / day)}d`
  return diff > 0 ? `in ${s}` : `${s} ago`
}

export function absTime(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleString()
}

export function kindLabel(kind: string): string {
  const s = kind.replace(/_/g, ' ')
  return s.charAt(0).toUpperCase() + s.slice(1)
}

export const LIVE_STATES: RoundState[] = ['queued', 'running', 'grading']

export function isLive(r: Pick<RoundSummary, 'state'>): boolean {
  return LIVE_STATES.includes(r.state)
}

export function roundTone(r: RoundSummary): PillTone {
  switch (r.state) {
    case 'graded':
      return r.grade?.passed ? 'green' : 'red'
    case 'running':
    case 'grading':
    case 'queued':
      return 'blue'
    case 'blocked':
      return 'amber'
    case 'failed':
      return 'red'
    default:
      return 'neutral'
  }
}

/** The grade chip's words: "Passed 13/13", "Failed 9/13", or the live state. */
export function roundChip(r: RoundSummary): string {
  if (r.state === 'graded' && r.grade) {
    return `${r.grade.passed ? 'Passed' : 'Failed'} ${r.grade.l1_passed}/${r.grade.l1_total}`
  }
  return kindLabel(r.state)
}

export function spendRatio(spend: number, cap: number): number {
  if (!cap || cap <= 0) return 0
  return Math.max(0, Math.min(1, spend / cap))
}

/* ---------------------------------------------------------------- Phase 2 */

/** Rhythm cadences the backend's next_fire() understands. */
export type CadenceMode = 'min' | 'day' | 'weekdays' | 'week' | 'month' | 'quarter'
export const DOWS = ['MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN'] as const
export type Dow = (typeof DOWS)[number]

export type Cadence = { mode: CadenceMode; n: number; dow: Dow }

export function parseEvery(every: string | null | undefined): Cadence {
  const e = (every ?? '').trim()
  const base: Cadence = { mode: 'day', n: 30, dow: 'MON' }
  const m = /^min:(\d+)$/.exec(e)
  if (m) return { ...base, mode: 'min', n: Math.max(1, Number(m[1])) }
  const w = /^week:([a-z]{3})$/i.exec(e)
  const dow = w?.[1].toUpperCase()
  if (dow && (DOWS as readonly string[]).includes(dow)) return { ...base, mode: 'week', dow: dow as Dow }
  if (e === 'weekdays') return { ...base, mode: 'weekdays' }
  if (e === 'month' || e === 'monthly') return { ...base, mode: 'month' }
  if (e === 'quarter' || e === 'quarterly') return { ...base, mode: 'quarter' }
  if (e === 'weekly') return { ...base, mode: 'week' }
  return base
}

export function buildEvery(c: Cadence): string {
  switch (c.mode) {
    case 'min': return `min:${Math.max(1, Math.round(c.n) || 1)}`
    case 'weekdays': return 'weekdays'
    case 'week': return `week:${c.dow}`
    case 'month': return 'month'
    case 'quarter': return 'quarter'
    default: return 'day'
  }
}

const DOW_LABEL: Record<Dow, string> = { MON: 'Mon', TUE: 'Tue', WED: 'Wed', THU: 'Thu', FRI: 'Fri', SAT: 'Sat', SUN: 'Sun' }

/** "Every 30 min", "Daily", "Weekdays", "Weekly on Mon", "Monthly", "Quarterly". */
export function everyLabel(every: string | null | undefined): string {
  const c = parseEvery(every)
  switch (c.mode) {
    case 'min': return c.n >= 60 && c.n % 60 === 0 ? `Every ${c.n / 60}h` : `Every ${c.n} min`
    case 'weekdays': return 'Weekdays'
    case 'week': return `Weekly on ${DOW_LABEL[c.dow]}`
    case 'month': return 'Monthly'
    case 'quarter': return 'Quarterly'
    default: return 'Daily'
  }
}
export { DOW_LABEL }

export const RHYTHM_MODELS: { value: string; label: string; hint: string }[] = [
  { value: 'haiku', label: 'Haiku', hint: '$ lowest cost, good for heartbeats and checks' },
  { value: 'sonnet', label: 'Sonnet', hint: '$$ drafting and weekly planning' },
  { value: 'opus', label: 'Opus', hint: '$$$ strategy and monthly reviews' },
  { value: 'fable', label: 'Fable', hint: '$$$$ only for the hardest calls' },
]

export function modelHint(model: string | null | undefined): string {
  const m = (model ?? '').toLowerCase()
  return RHYTHM_MODELS.find(x => m.includes(x.value))?.hint ?? ''
}

/** "claude-sonnet-5-5" -> "Sonnet"; unknown ids pass through. */
export function modelShort(model: string | null | undefined): string {
  const m = (model ?? '').toLowerCase()
  return RHYTHM_MODELS.find(x => m.includes(x.value))?.label ?? (model || '')
}

export type StatusMeta = { label: string; tone: PillTone; dot: string; pulse: boolean; rank: number }

/** Team thread status: words, colour and sort rank (needs-you first). */
export function teamStatusMeta(status: string): StatusMeta {
  switch (status) {
    case 'waiting_you': return { label: 'Waiting on you', tone: 'orange', dot: 'bg-orange', pulse: false, rank: 0 }
    case 'asked_input': return { label: 'Asked for input', tone: 'amber', dot: 'bg-amber', pulse: false, rank: 1 }
    case 'stalled': return { label: 'Stalled', tone: 'red', dot: 'bg-red', pulse: false, rank: 2 }
    case 'running': return { label: 'Running', tone: 'blue', dot: 'bg-blue', pulse: true, rank: 3 }
    case 'done': return { label: 'Done', tone: 'green', dot: 'bg-green', pulse: false, rank: 5 }
    default: return { label: kindLabel(status || 'idle'), tone: 'neutral', dot: 'bg-ink-muted', pulse: false, rank: 4 }
  }
}

export const EVENT_LABEL: Record<string, string> = {
  spawn: 'Started a thread',
  answer: 'Answered',
  nudge: 'Nudged',
  close: 'Closed',
  evaluate: 'Evaluated',
  notify: 'Notified you',
  pause: 'Paused',
  round: 'Ran a round',
}

/** Charter list fields come as string[] or a single string; normalise. */
export function asList(v: unknown): string[] {
  if (Array.isArray(v)) return v.map(x => (typeof x === 'string' ? x : JSON.stringify(x)))
  if (typeof v === 'string' && v.trim()) return [v]
  return []
}

export function asText(v: unknown): string {
  return typeof v === 'string' ? v : v == null ? '' : String(v)
}
