import type { NeoReleaseJob } from '../../lib/api'

/**
 * How the Releases pane SAYS a job (Avery: "If it's not an error,
 * shouldn't show an error. If it is an error, it should show up."). Pure
 * functions so the mapping is unit-tested apart from the React tree.
 *
 * look:
 *   working   queued or running (queued reads "Starting…", never bare "queued")
 *   done      finished OK (muted green check)
 *   failed    the NEWEST job of its action failed: red, the only red there is
 *   resolved  failed, then a later job of the same action succeeded (grey X)
 *   retried   failed, then a later attempt of the same action also ran (grey X)
 */
export type JobLook = 'working' | 'done' | 'failed' | 'resolved' | 'retried'

export function isActive(j: Pick<NeoReleaseJob, 'state'>): boolean {
  return j.state === 'queued' || j.state === 'running'
}

export function isFailure(j: Pick<NeoReleaseJob, 'state'>): boolean {
  return j.state === 'failed' || j.state === 'refused'
}

export function jobLook(j: NeoReleaseJob): JobLook {
  if (isActive(j)) return 'working'
  if (!isFailure(j)) return 'done'
  if (j.superseded || j.superseded_by) return 'resolved'
  // Older payloads have no `current`: treat a failure as current then, so a
  // real problem is never hidden.
  return j.current === false ? 'retried' : 'failed'
}

export function actionName(j: Pick<NeoReleaseJob, 'action'>): string {
  if (j.action === 'sync-desktop') return 'Desktop app update'
  return j.action === 'publish-stable' ? 'Publish to stable' : 'Cut beta'
}

export function jobVersion(j: NeoReleaseJob): string | null {
  const r = (j.result && typeof j.result === 'object' ? j.result : {}) as {
    version?: string; publish?: { version?: string }
  }
  return j.version || r.version || r.publish?.version || null
}

/** The headline of a row: a version or a short sha, never the raw job id. */
export function jobSubject(j: NeoReleaseJob): string {
  const v = jobVersion(j)
  if (v) return v
  return j.sha ? j.sha.slice(0, 10) : ''
}

export function stateWord(j: NeoReleaseJob): string {
  if (j.state === 'queued') return 'Starting… (usually under a minute)'
  if (j.state === 'running') return 'Working…'
  if (j.state === 'done') return 'Done'
  if (j.state === 'refused') return 'Refused'
  return 'Failed'
}

/** Banner text while a job is in flight. */
export function workingLine(j: NeoReleaseJob): string {
  if (j.action === 'publish-stable') {
    return `Publishing ${jobVersion(j) || 'the beta'} to stable…`
  }
  if (j.action === 'sync-desktop') return 'Updating the desktop app on this server from stable…'
  return `Building ${j.sha ? j.sha.slice(0, 10) : 'a release'}…`
}

/** Green line once the job a tap started has finished. */
export function successLine(j: NeoReleaseJob): string {
  const v = jobVersion(j)
  if (j.action === 'publish-stable') return v ? `Stable is now ${v}` : 'Published to stable'
  if (j.action === 'sync-desktop') return j.desktop_summary || 'Desktop app on this server is up to date with stable'
  return v ? `Beta ${v} built and published` : 'Beta built and published'
}

export function newestActive(jobs: NeoReleaseJob[]): NeoReleaseJob | null {
  return jobs.find(isActive) ?? null
}

/** The one job that makes the page red: the newest of its action, failed. */
export function currentProblem(jobs: NeoReleaseJob[]): NeoReleaseJob | null {
  return jobs.find(j => jobLook(j) === 'failed') ?? null
}

export function errorSummary(j: NeoReleaseJob): string {
  return j.error_summary || (j.error ? j.error.split('\n')[0].slice(0, 120) : 'No reason recorded')
}

// ------------------------------------------------------------ time

function toDate(v: number | string | null | undefined): Date | null {
  if (v === null || v === undefined || v === '') return null
  const d = typeof v === 'number' ? new Date(v * 1000) : new Date(v)
  return Number.isNaN(d.getTime()) ? null : d
}

export function jobWhen(j: NeoReleaseJob): Date | null {
  return toDate(j.finished_at) || toDate(j.started_at) || toDate(j.created_at)
}

function sameDay(a: Date, b: Date) {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate()
}

export function dayLabel(d: Date, now: Date = new Date()): string {
  if (sameDay(d, now)) return 'Today'
  const y = new Date(now)
  y.setDate(now.getDate() - 1)
  if (sameDay(d, y)) return 'Yesterday'
  return d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' })
}

export function clock(d: Date): string {
  return d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })
}

export function relative(d: Date, now: Date = new Date()): string {
  const s = Math.max(0, Math.round((now.getTime() - d.getTime()) / 1000))
  if (s < 45) return 'just now'
  const m = Math.round(s / 60)
  if (m < 60) return `${m} min ago`
  const h = Math.round(m / 60)
  if (h < 24) return `${h} hr ago`
  const days = Math.round(h / 24)
  return `${days} day${days === 1 ? '' : 's'} ago`
}

/** "Today 2:05 PM" / "Yesterday 7:22 AM" / "Tue, Nov 17 7:22 AM". */
export function when(v: number | string | null | undefined, now: Date = new Date()): string {
  const d = toDate(v)
  return d ? `${dayLabel(d, now)} ${clock(d)}` : '—'
}

export function duration(s: number | null | undefined): string {
  if (s === null || s === undefined || s < 0) return ''
  if (s < 60) return `took ${Math.max(1, Math.round(s))}s`
  const m = Math.floor(s / 60)
  const r = Math.round(s % 60)
  if (m < 60) return `took ${m}m${r ? ` ${r}s` : ''}`
  return `took ${Math.floor(m / 60)}h ${m % 60}m`
}

export function resolvedLine(j: NeoReleaseJob): string {
  const sb = j.superseded_by
  if (!sb) return 'Retried later'
  const d = toDate(sb.finished_at)
  const on = d ? ` on ${d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}` : ''
  return `Resolved - fixed by ${sb.version || 'a later run'}${on}`
}

/** Newest-first jobs grouped by local day, keeping order. */
export function groupByDay(jobs: NeoReleaseJob[], now: Date = new Date()): { day: string; jobs: NeoReleaseJob[] }[] {
  const out: { day: string; jobs: NeoReleaseJob[] }[] = []
  for (const j of jobs) {
    const d = jobWhen(j)
    const day = d ? dayLabel(d, now) : 'Unknown date'
    const last = out[out.length - 1]
    if (last && last.day === day) last.jobs.push(j)
    else out.push({ day, jobs: [j] })
  }
  return out
}
