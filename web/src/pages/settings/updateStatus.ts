/**
 * Settings > Updates live status: pure mapping from what
 * /api/neo/updates returns (plus what this page saw locally: failed polls,
 * the moment Restart was tapped) to what the page shows. No React here, so
 * every state is unit-tested in updateStatus.test.ts.
 *
 * Small local time helpers on purpose: the release-status branch has its own
 * and is not merged yet; when it is, these can fold into one.
 */
import type { NeoInstallProgress, NeoOsPatch, NeoUpdates } from '../../lib/api'

/**
 * What a person reads for a release: "Neo 3.7 (build 2026.12.28.1)", or the
 * bare build number of a release without a name. Only for showing: compare
 * and send the build number.
 */
export function shownVersion(version: string | null | undefined, name?: string | null): string {
  if (!version) return ''
  return typeof name === 'string' && /^\d{1,3}(\.\d{1,3}){1,3}$/.test(name) ? `Neo ${name} (build ${version})` : version
}

export type Tone = 'neutral' | 'busy' | 'good' | 'bad'

// ---------------------------------------------------------------------------
// time
// ---------------------------------------------------------------------------

export function toMs(v: number | string | null | undefined): number | null {
  if (v === null || v === undefined || v === '') return null
  // epoch numbers from the server are seconds; ISO strings parse as-is
  const ms = typeof v === 'number' ? (v < 1e12 ? v * 1000 : v) : Date.parse(v)
  return Number.isNaN(ms) ? null : ms
}

function sameDay(a: Date, b: Date): boolean {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate()
}

/** "Today 2:18 PM", "Yesterday 9:02 AM", "Tue, Nov 17 2:18 PM" in the viewer's zone. */
export function fmtLocal(v: number | string | null | undefined, now: number = Date.now()): string {
  const ms = toMs(v)
  if (ms === null) return '—'
  const d = new Date(ms)
  const n = new Date(now)
  const time = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
  if (sameDay(d, n)) return `Today ${time}`
  const y = new Date(now)
  y.setDate(y.getDate() - 1)
  if (sameDay(d, y)) return `Yesterday ${time}`
  const day = d.toLocaleDateString([], {
    weekday: 'short', month: 'short', day: 'numeric',
    ...(d.getFullYear() !== n.getFullYear() ? { year: 'numeric' } : {}),
  })
  return `${day} ${time}`
}

/** "just now", "8 min ago", "3 h ago", "2 days ago" (or "in 5 min"). */
export function fmtRel(v: number | string | null | undefined, now: number = Date.now()): string {
  const ms = toMs(v)
  if (ms === null) return ''
  const diff = Math.round((now - ms) / 1000)
  const a = Math.abs(diff)
  let s: string
  if (a < 45) return 'just now'
  if (a < 3600) s = `${Math.max(1, Math.round(a / 60))} min`
  else if (a < 86400) s = `${Math.round(a / 3600)} h`
  else { const d = Math.round(a / 86400); s = `${d} day${d === 1 ? '' : 's'}` }
  return diff >= 0 ? `${s} ago` : `in ${s}`
}

/** "Today 2:18 PM (8 min ago)". */
export function fmtWhenRel(v: number | string | null | undefined, now: number = Date.now()): string {
  const abs = fmtLocal(v, now)
  if (abs === '—') return abs
  const rel = fmtRel(v, now)
  return rel ? `${abs} (${rel})` : abs
}

/** 42 -> "42s", 69 -> "1m 9s", 3720 -> "1h 2m". */
export function fmtDuration(s: number | null | undefined): string {
  if (s === null || s === undefined || !Number.isFinite(s) || s < 0) return ''
  const t = Math.round(s)
  if (t < 60) return `${t}s`
  if (t < 3600) { const m = Math.floor(t / 60); const r = t % 60; return r ? `${m}m ${r}s` : `${m}m` }
  const h = Math.floor(t / 3600); const m = Math.floor((t % 3600) / 60)
  return m ? `${h}h ${m}m` : `${h}h`
}

/** Seconds of uptime -> "12 min", "3 h", "4 days". */
export function fmtSpan(s: number | null | undefined): string {
  if (s === null || s === undefined || !Number.isFinite(s) || s < 0) return ''
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))} min`
  if (s < 86400) return `${Math.round(s / 3600)} h`
  const d = Math.round(s / 86400)
  return `${d} day${d === 1 ? '' : 's'}`
}

// ---------------------------------------------------------------------------
// Neo install
// ---------------------------------------------------------------------------

/** Updater ``state`` values that mean an install is under way. */
const ACTIVE_STATES = new Set([
  'requested', 'checking', 'downloading', 'verifying', 'unpacking', 'localmods', 'venvs',
  'draining', 'stopping', 'migrating', 'flipping', 'restarting', 'health', 'rolling_back',
])
/** Steps during which Neo's own web service is down: failed polls are expected. */
const NEO_DOWN_STEPS = new Set(['stopping', 'snapshot', 'migrating', 'flipping', 'restarting', 'health', 'rolling_back'])

export type InstallView =
  | { kind: 'idle'; text: ''; tone: 'neutral' }
  | { kind: 'starting'; text: string; tone: Tone }
  | { kind: 'running'; text: string; label: string; index: number; total: number; elapsedS: number | null; tone: Tone }
  | { kind: 'reconnecting'; text: string; label: string | null; index: number; total: number; elapsedS: number | null; tone: Tone }
  | { kind: 'done'; text: string; tone: Tone; at: string | null }
  /** folded: the text already says it in plain words, so the detail goes behind a link. */
  | { kind: 'failed'; text: string; detail: string | null; folded: boolean; tone: Tone; at: string | null }

export type LiveSeen = {
  /** Consecutive failed polls since the last good answer. */
  failures: number
  /** This page tapped Install (epoch ms) and has not yet seen it finish. */
  tappedAt?: number | null
}

/** True while the page should keep polling for the install. */
export function installActive(d: Pick<NeoUpdates, 'status' | 'pending_request'> | null | undefined): boolean {
  if (!d) return false
  const p = d.status?.progress
  if (p?.active) return true
  if (d.pending_request && (d.pending_request.action === 'install' || d.pending_request.action === 'install-now')) return true
  return ACTIVE_STATES.has(String(d.status?.state || ''))
}

export function installView(
  d: Pick<NeoUpdates, 'status' | 'pending_request'> | null | undefined,
  seen: LiveSeen,
  now: number = Date.now(),
): InstallView {
  const p: NeoInstallProgress | null | undefined = d?.status?.progress
  const state = String(d?.status?.state || '')
  const shown = (v: string) => shownVersion(v, d?.status?.release_names?.[v])
  const elapsed = (from?: string | null) => {
    const ms = toMs(from ?? null)
    return ms === null ? null : Math.max(0, Math.round((now - ms) / 1000))
  }
  // Neo's web service is down mid-install: expected, neutral, keep polling.
  if (seen.failures > 0 && (seen.tappedAt || p?.active || ACTIVE_STATES.has(state))) {
    return {
      kind: 'reconnecting', tone: 'busy',
      text: 'Neo is restarting… reconnecting',
      label: p?.label ?? null, index: p?.index ?? 0, total: p?.total ?? 0,
      elapsedS: elapsed(p?.started_at),
    }
  }
  if (p?.active) {
    if (!p.step) return { kind: 'starting', tone: 'busy', text: 'Starting the update…' }
    const label = p.label || p.step
    const index = p.index ?? 0
    const total = p.total ?? 0
    const to = p.to_version ? ` ${shown(p.to_version)}` : ''
    return {
      kind: 'running', tone: 'busy', label, index, total, elapsedS: elapsed(p.started_at),
      text: state === 'rolling_back' ? `Rolling back${p.from_version ? ` to ${shown(p.from_version)}` : ''}…`
        : `Installing${to}: ${label}${total ? ` (step ${index} of ${total})` : ''}`,
    }
  }
  if (ACTIVE_STATES.has(state) || (d?.pending_request && /^install/.test(d.pending_request.action))) {
    if (state === 'rolling_back') return { kind: 'starting', tone: 'busy', text: 'Rolling back…' }
    return { kind: 'starting', tone: 'busy', text: state && state !== 'requested' && state !== 'idle'
      ? `Installing: ${state}…` : 'Starting the update…' }
  }
  if (p && !p.active && p.result) {
    const when = fmtLocal(p.finished_at ?? null, now)
    if (p.result === 'success') {
      const took = fmtDuration(p.duration_s)
      return {
        kind: 'done', tone: 'good', at: p.finished_at ?? null,
        text: `Installed ${p.to_version ? shown(p.to_version) : 'the update'} · ${when}${took ? ` · took ${took}` : ''}`,
      }
    }
    if (p.result === 'up-to-date') {
      return { kind: 'done', tone: 'good', at: p.finished_at ?? null, text: `Nothing newer to install · ${when}` }
    }
    const what = p.result === 'paused' ? 'Update paused' : 'Update failed'
    const step = p.failed_label ? ` at "${p.failed_label}"` : ''
    const why = p.failed_step === 'restarting' || p.failed_step === 'health' ? 'The new version did not start properly' : 'The new version could not be installed'
    const rb = p.rolled_back_to ? ` ${why}, so Neo went back to ${shown(p.rolled_back_to)}; nothing changed.` : ''
    return {
      kind: 'failed', tone: 'bad', at: p.finished_at ?? null,
      text: `${what}${p.to_version ? ` (${shown(p.to_version)})` : ''}${step} · ${when}.${rb}`,
      detail: p.reason ?? null, folded: !!p.rolled_back_to,
    }
  }
  return { kind: 'idle', text: '', tone: 'neutral' }
}

/** Plain labels for the stepper; mirrors INSTALL_STEPS in neo/install/neo_update.py. */
export const STEP_LABELS: Record<string, string> = {
  checking: 'Checking for updates', downloading: 'Downloading', verifying: 'Checking signature',
  unpacking: 'Unpacking', localmods: 'Re-applying local changes', venvs: 'Preparing Python packages',
  draining: 'Waiting for running tasks', stopping: 'Stopping Neo', snapshot: 'Backing up data',
  migrating: 'Updating the database', flipping: 'Switching versions', restarting: 'Starting Neo',
  health: 'Health check',
}

export type StepItem = { key: string; label: string; state: 'done' | 'current' | 'todo' }

/** The stepper rows: steps before the current one are done. */
export function stepList(p: NeoInstallProgress | null | undefined): StepItem[] {
  const steps = p?.steps ?? []
  const cur = p?.step ? steps.indexOf(p.step) : -1
  return steps.map((key, i) => ({
    key,
    label: key === p?.step && p?.label ? p.label : (STEP_LABELS[key] ?? key),
    state: cur < 0 ? 'todo' : i < cur ? 'done' : i === cur ? 'current' : 'todo',
  }))
}

/** Whether a failed poll is expected right now (Neo's web is restarting). */
export function expectOffline(d: Pick<NeoUpdates, 'status'> | null | undefined): boolean {
  const p = d?.status?.progress
  return !!(p?.active && p.step && NEO_DOWN_STEPS.has(p.step)) || NEO_DOWN_STEPS.has(String(d?.status?.state || ''))
}

// ---------------------------------------------------------------------------
// security updates
// ---------------------------------------------------------------------------

export type SecurityView =
  | { kind: 'none'; text: ''; tone: 'neutral' }
  | { kind: 'requested' | 'running'; text: string; tone: Tone }
  | { kind: 'done' | 'failed'; text: string; detail: string | null; tone: Tone }

export function securityView(
  la: NeoOsPatch['last_apply'] | undefined,
  now: number = Date.now(),
  /** This page tapped Apply (epoch ms): until the record moves past it, the tap is "requested". */
  tappedAt: number | null = null,
): SecurityView {
  if (tappedAt !== null) {
    const seen = Math.max(toMs(la?.requested_at) ?? 0, toMs(la?.started_at) ?? 0, toMs(la?.finished_at) ?? 0)
    if (seen < tappedAt - 5000) {
      return { kind: 'requested', tone: 'busy', text: `Security updates requested · ${fmtWhenRel(tappedAt, now)} · waiting to start…` }
    }
  }
  if (!la) return { kind: 'none', text: '', tone: 'neutral' }
  const by = la.by ? ` by ${la.by}` : ''
  if (la.state === 'requested') {
    return { kind: 'requested', tone: 'busy', text: `Security updates requested${by} · ${fmtWhenRel(la.requested_at, now)} · waiting to start…` }
  }
  if (la.state === 'running') {
    const ms = toMs(la.started_at)
    const el = ms === null ? '' : ` · ${fmtDuration(Math.max(0, (now - ms) / 1000))} so far`
    return { kind: 'running', tone: 'busy', text: `Installing security updates${by}…${el}` }
  }
  const n = la.package_count ?? la.installed?.length
  const took = fmtDuration(la.duration_s)
  const when = fmtLocal(la.finished_at ?? la.started_at ?? null, now)
  if (la.state === 'done') {
    const what = n === undefined ? 'Security updates installed'
      : n === 0 ? 'Security updates checked: nothing to install'
        : `Installed ${n} security update${n === 1 ? '' : 's'}`
    return {
      kind: 'done', tone: 'good', text: `${what} · ${when}${took ? ` · took ${took}` : ''}${by}`,
      detail: la.installed?.length ? la.installed.join(', ') : null,
    }
  }
  return {
    kind: 'failed', tone: 'bad', text: `Security updates failed · ${when}${by}`,
    detail: la.reason || la.error || null,
  }
}

// ---------------------------------------------------------------------------
// restart
// ---------------------------------------------------------------------------

/** How long the page waits for the server before calling the restart failed. */
export const RESTART_GIVE_UP_MS = 5 * 60 * 1000

export type RestartLive = {
  /** When Restart was tapped on this page (epoch ms). */
  tappedAt: number
  /** A poll has failed since the tap: the server really went down. */
  sawOffline: boolean
  /** Consecutive failed polls right now. */
  failures: number
}

export type RestartView =
  | { kind: 'none'; text: ''; tone: 'neutral' }
  | { kind: 'going_offline' | 'offline'; text: string; tone: Tone }
  | { kind: 'back' | 'done'; text: string; tone: Tone }
  | { kind: 'failed' | 'refused'; text: string; detail: string | null; tone: Tone }

/** The live view while this page is waiting for a restart (null when not waiting). */
export function restartLiveView(
  live: RestartLive | null,
  lr: NeoOsPatch['last_reboot'] | undefined,
  server: NeoOsPatch['server'] | undefined,
  now: number = Date.now(),
): RestartView | null {
  if (!live) return null
  const bootMs = toMs(server?.boot_at ?? null)
  const bootedSinceTap = bootMs !== null && bootMs > live.tappedAt - 5000
  if (live.failures === 0 && (bootedSinceTap || (lr?.state === 'done' && toMs(lr.at) !== null && (toMs(lr.at) as number) >= live.tappedAt - 60000))) {
    const took = lr?.offline_s ?? Math.round((now - live.tappedAt) / 1000)
    return { kind: 'back', tone: 'good', text: `Back online · took ${fmtDuration(took)}` }
  }
  if (live.failures === 0 && (lr?.state === 'refused' || lr?.state === 'failed')
    && toMs(lr.at) !== null && (toMs(lr.at) as number) >= live.tappedAt - 60000) {
    return { kind: lr.state === 'refused' ? 'refused' : 'failed', tone: 'bad',
      text: lr.state === 'refused' ? 'Restart refused' : 'Restart failed', detail: lr.error ?? null }
  }
  if (now - live.tappedAt > RESTART_GIVE_UP_MS) {
    return { kind: 'failed', tone: 'bad', detail: null,
      text: live.sawOffline || live.failures > 0
        ? 'The server has not come back after 5 minutes. Check it from the hosting console.'
        : 'The server did not go offline within 5 minutes; the restart may not have started.' }
  }
  if (live.failures > 0 || live.sawOffline) {
    return { kind: 'offline', tone: 'busy', text: 'Offline, waiting for it to come back…' }
  }
  return { kind: 'going_offline', tone: 'busy', text: 'Restarting… going offline' }
}

/** The settled "Last restart" row from the server record. */
export function restartView(lr: NeoOsPatch['last_reboot'] | undefined, now: number = Date.now()): RestartView {
  if (!lr) return { kind: 'none', text: '', tone: 'neutral' }
  const by = lr.by ? ` · requested by ${lr.by}` : ''
  const when = fmtWhenRel(lr.at, now)
  if (lr.state === 'done') {
    const back = lr.back_online_at ? ` · back online ${fmtLocal(lr.back_online_at, now)}` : ''
    const took = lr.offline_s !== undefined ? ` (offline ${fmtDuration(lr.offline_s)})` : ''
    return { kind: 'done', tone: 'good', text: `Restarted ${when}${back}${took}${by}` }
  }
  if (lr.state === 'rebooting') {
    return { kind: 'going_offline', tone: 'busy', text: `Restart requested ${when}${by} · waiting for the server` }
  }
  return {
    kind: lr.state === 'refused' ? 'refused' : 'failed', tone: 'bad',
    text: `Restart ${lr.state === 'refused' ? 'refused' : 'failed'} · ${when}${by}`,
    detail: lr.error ?? null,
  }
}

/** "Server up since Today 2:21 PM (12 min)". */
export function serverUpText(server: NeoOsPatch['server'] | undefined, now: number = Date.now()): string | null {
  if (!server?.boot_at) return null
  const span = fmtSpan(server.uptime_s ?? ((now - (toMs(server.boot_at) as number)) / 1000))
  return `Server up since ${fmtLocal(server.boot_at, now)}${span ? ` (${span})` : ''}`
}
