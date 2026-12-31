import type { TaskWorkerHeartbeat, TaskWorkerItem, TaskWorkerModel, TaskWorkers, TaskWorkerStatus } from '../../lib/api'

/* Pure view-model for the task worker panel. Kept free of React
 * so the sort / badge / state rules are unit-tested on their own. */

export const PANEL_POLL_MS = 5000
export const BADGE_POLL_MS = 30000

export type WorkerMeta = { label: string; dot: string; pulse: boolean; rank: number; live: boolean; border: string }

export function workerStatusMeta(status: TaskWorkerStatus | string): WorkerMeta {
  switch (status) {
    case 'waiting_you': return { label: 'Waiting on you', dot: 'bg-orange', pulse: false, rank: 0, live: true, border: 'border-orange' }
    case 'possibly_hung': return { label: 'Possibly hung', dot: 'bg-amber', pulse: false, rank: 1, live: true, border: 'border-amber' }
    case 'running': return { label: 'Running', dot: 'bg-blue', pulse: true, rank: 2, live: true, border: 'border-line' }
    case 'queued': return { label: 'Queued', dot: 'bg-ink-muted', pulse: false, rank: 3, live: true, border: 'border-line' }
    case 'failed': return { label: 'Failed', dot: 'bg-red', pulse: false, rank: 4, live: false, border: 'border-red' }
    case 'done': return { label: 'Done', dot: 'bg-green', pulse: false, rank: 5, live: false, border: 'border-line' }
    default: return { label: String(status || 'Unknown'), dot: 'bg-ink-muted', pulse: false, rank: 6, live: false, border: 'border-line' }
  }
}

/** Live first (needs-you, hung, running, queued), then finished; newest
 *  activity first inside a rank. Mirrors the server's sort_items. */
export function sortWorkers(items: TaskWorkerItem[]): TaskWorkerItem[] {
  return items.slice().sort((a, b) => {
    const la = workerStatusMeta(a.status).live, lb = workerStatusMeta(b.status).live
    if (la !== lb) return la ? -1 : 1
    if (la) {
      const r = workerStatusMeta(a.status).rank - workerStatusMeta(b.status).rank
      if (r) return r
    }
    return (b.last_activity_at ?? b.started_at ?? 0) - (a.last_activity_at ?? a.started_at ?? 0)
  })
}

export function splitWorkers(items: TaskWorkerItem[]): { live: TaskWorkerItem[]; finished: TaskWorkerItem[] } {
  const s = sortWorkers(items)
  return { live: s.filter(i => workerStatusMeta(i.status).live), finished: s.filter(i => !workerStatusMeta(i.status).live) }
}

export type PanelState =
  | { kind: 'loading' }
  | { kind: 'scan_failed' }
  | { kind: 'empty' }
  | { kind: 'list'; live: TaskWorkerItem[]; finished: TaskWorkerItem[] }

/** What the panel body shows. A server that could not read worker state
 *  (scan_failed, or items failed to build) is NEVER shown as "none running":
 *  that is the fail-closed rule the backend follows too. */
export function panelState(data: TaskWorkers | null): PanelState {
  if (!data) return { kind: 'loading' }
  if (data.scan_failed || data.items_error || !Array.isArray(data.items)) return { kind: 'scan_failed' }
  if (data.items.length === 0) return { kind: 'empty' }
  const { live, finished } = splitWorkers(data.items)
  if (live.length === 0 && finished.length === 0) return { kind: 'empty' }
  return { kind: 'list', live, finished }
}

export type Badge = {
  count: number
  tone: 'none' | 'running' | 'alert'
  /** How many live workers wait on the human / look hung, and how many
   *  failures are still the newest word (not followed by later work). */
  waiting: number
  hung: number
  failed: number
  /** Accessible label naming exactly what is wrong. */
  label: string
}

function endedAt(i: TaskWorkerItem): number {
  return i.finished_at ?? i.last_activity_at ?? i.started_at ?? 0
}

/** A failure is STALE once later work followed it: a successful finish
 *  newer than the failure, or a live worker started after it (
 *  polish: an old, already-superseded check kept the badge orange as
 *  "1 running, needs attention" beside a healthy job). */
export function unsupersededFailures(items: TaskWorkerItem[]): TaskWorkerItem[] {
  return items.filter(f => {
    if (f.status !== 'failed') return false
    const t = endedAt(f)
    return !items.some(o => o !== f && (
      (o.status === 'done' && endedAt(o) > t) ||
      (workerStatusMeta(o.status).live && (o.started_at ?? 0) > t)
    ))
  })
}

/** Header badge: the number of live workers; 'alert' (orange) ONLY when a
 *  worker waits on the human, looks hung, or a failure is not yet followed
 *  by later work. The label names the problem ("1 running, 1 failed
 *  recently"), never a vague "needs attention" beside a healthy job. */
export function workerBadge(data: TaskWorkers | null): Badge {
  const items = data && Array.isArray(data.items) ? data.items : []
  const live = items.filter(i => workerStatusMeta(i.status).live)
  const waiting = live.filter(i => i.status === 'waiting_you').length
  const hung = live.filter(i => i.status === 'possibly_hung').length
  const running = live.length - waiting - hung
  const failed = unsupersededFailures(items).length
  const alert = waiting + hung + failed > 0
  const parts: string[] = []
  if (running) parts.push(`${running} running`)
  if (waiting) parts.push(`${waiting} waiting on you`)
  if (hung) parts.push(`${hung} possibly hung`)
  if (failed) parts.push(`${failed} failed recently`)
  return {
    count: live.length,
    tone: alert ? 'alert' : live.length ? 'running' : 'none',
    waiting, hung, failed,
    label: parts.length ? `Workers: ${parts.join(', ')}` : 'Workers',
  }
}

/** "now", "3m ago", "2h ago" from epoch seconds. */
export function relSecs(ts: number | null | undefined, nowSecs: number = Date.now() / 1000): string {
  if (!ts) return ''
  const d = Math.max(0, nowSecs - ts)
  if (d < 60) return 'now'
  if (d < 3600) return `${Math.round(d / 60)}m ago`
  if (d < 86400) return `${Math.round(d / 3600)}h ago`
  return `${Math.round(d / 86400)}d ago`
}

export const KIND_LABEL: Record<string, string> = { turn: 'Turn', job: 'Job', pane: 'Browser' }

/* ---- model chip ("I wanna know what model each worker is running") */

/** The chip's words. The server never guesses, so neither does this: no
 *  model -> no chip (null). A model only asked for with --model, not yet
 *  confirmed by a transcript, says so. */
export function modelChipText(m: TaskWorkerModel | null | undefined): string | null {
  if (!m || !m.ids?.length) return null
  const label = m.label || m.ids[0]
  const extra = m.ids.length > 1 ? ` +${m.ids.length - 1}` : ''
  return m.requested ? `Requested: ${label}` : `${label}${extra}`
}

/** Tooltip: the exact ids, and where the answer came from. */
export function modelTitle(m: TaskWorkerModel | null | undefined): string | undefined {
  if (!m || !m.ids?.length) return undefined
  const src = m.source === 'requested' ? 'requested with --model, not yet confirmed'
    : m.source === 'turn' ? "from this turn's own output"
      : 'from its session transcripts'
  return `${m.ids.join(', ')} (${src})`
}

/* ---- heartbeat ("something akin to a heartbeat graph") */

/** SVG path data for the tile background, in a 0..n x 0..100 box (y down).
 *  A null bucket is a GAP (nothing could see it): the area is broken there,
 *  never drawn as flat. Returns '' when there is nothing to draw. */
export function heartbeatPath(hb: TaskWorkerHeartbeat | null | undefined): string {
  const counts = hb?.counts
  if (!counts || counts.length === 0) return ''
  const max = Math.max(1, ...counts.map(c => c ?? 0))
  const segs: string[] = []
  let run: [number, number][] = []
  const flush = () => {
    if (!run.length) return
    const x0 = run[0][0], x1 = run[run.length - 1][0] + 1
    let d = `M${x0} 100`
    for (const [x, c] of run) {
      const y = 100 - (c / max) * 92
      d += ` L${x} ${y.toFixed(1)} L${x + 1} ${y.toFixed(1)}`
    }
    d += ` L${x1} 100 Z`
    segs.push(d)
    run = []
  }
  counts.forEach((c, i) => {
    if (c == null) flush()
    else run.push([i, c])
  })
  flush()
  return segs.join(' ')
}

/** The detail header draws its heartbeat only from this many events up: with
 *  fewer, a strip reads as a stray mark, and the Activity row already says it. */
export const HEARTBEAT_MIN_EVENTS = 3

/** Total events the heartbeat saw (null buckets are gaps, not zero). */
export function heartbeatEvents(hb: TaskWorkerHeartbeat | null | undefined): number {
  return (hb?.counts ?? []).reduce<number>((a, c) => a + (c ?? 0), 0)
}

/** Words for screen readers / the detail: "12 events in the last 30 min". */
export function heartbeatSummary(hb: TaskWorkerHeartbeat | null | undefined): string | null {
  if (!hb?.counts?.length) return null
  const seen = hb.counts.filter(c => c != null) as number[]
  if (!seen.length) return null
  const total = seen.reduce((a, b) => a + b, 0)
  const mins = Math.round((hb.counts.length * hb.step) / 60)
  const span = mins >= 120 ? `${Math.round(mins / 60)} h` : `${mins} min`
  return total === 0 ? `No activity in the last ${span}` : `${total} event${total === 1 ? '' : 's'} over ${span}`
}
