import { useCallback, useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { AccentButton } from '../../components/ui'
import { useAdminPane, PaneShell } from './OrgPanes'
import { useStartNeoTask } from '../home/shared'
import { CheckCircle, Warning } from '@phosphor-icons/react'
import { ActiveJobBanner, ReleaseSummary, ReleaseTimeline } from './ReleaseTimeline'
import { ChannelTable, ReadyToRelease, RecentBuilds } from './ReleaseCutFlow'
import { AutoReleaseSection } from './AutoReleaseSection'
import { LocalChangesSection } from './LocalChangesSection'
import { newestActive, successLine } from './releaseStatus'
import {
  fmtDuration, fmtWhenRel, installActive, installView, restartLiveView, restartView, securityView,
  serverUpText, stepList, toMs, type InstallView, type RestartLive, type RestartView, type SecurityView, type Tone,
  shownVersion,
} from './updateStatus'
import {
  isAdminRole,
  type ApiError,
  getNeoUpdates,
  putNeoUpdateSettings,
  checkNeoUpdates,
  installNeoUpdate,
  applyNeoOsSecurity,
  rebootNeoServer,
  type NeoTurnFirewall,
  type NeoOsPatch,
  type NeoOsSchedule,
  putNeoOsSchedule,
  createNeoInvite,
  NEO_INVITE_TTL_HOURS,
  type NeoInviteTtlHours,
  listNeoInvites,
  revokeNeoInvite,
  listNeoInstallations,
  revokeNeoInstallation,
  type NeoUpdates,
  type NeoUpdateSettings,
  type NeoCheckResult,
  type NeoInvite,
  type NeoFleet,
  getNeoReleases,
  cutNeoBeta,
  publishNeoStable,
  syncNeoDesktop,
  type NeoDesktopStatus,
  type NeoReleases,
  type NeoReleaseJob,
  getNeoSigningKey,
  neoSigningKeyAction,
  neoPublicKeyUrl,
  downloadNeoKeyBackup,
  type NeoSigningKey,
  type NeoSigningKeyState,
  type NeoSigningKeyAction,
  type NeoInstallProgress,
} from '../../lib/api'

/**
 * Settings > Updates (every Neo instance) and, on the publishing instance
 * only, Settings > Fleet and Settings > Invites.
 *
 * Updates reads $NEO_DATA/update-status.json through /api/neo/updates
 * (written by the updater); Install only QUEUES a request the updater picks
 * up — the web process never restarts itself. The share-stats toggle is OFF
 * by default and the panel lists, from the server, exactly what turning it on
 * sends.
 */

const SECTION = 'rounded-card border border-line bg-paper p-5'

function fmtWhen(v: number | string | null | undefined): string {
  if (v === null || v === undefined || v === '') return '—'
  // viewer's own zone plus relative: "Today 2:18 PM (8 min ago)"
  return toMs(v) === null ? String(v) : fmtWhenRel(v)
}

/** Live poll cadence while an install, restart or security run is in flight. */
const LIVE_POLL_MS = 2000

const TONE: Record<Tone, string> = {
  neutral: 'border-line bg-paper text-ink',
  busy: 'border-line bg-paper text-ink',
  good: 'border-green bg-green-soft text-green-deep',
  bad: 'border-red bg-red-soft text-red-deep',
}

function StatusLine({ tone, text, detail, folded, children }: {
  tone: Tone; text: string; detail?: string | null; folded?: boolean; children?: React.ReactNode
}) {
  return (
    <div role="status" className={clsx('mt-3 rounded-lg border p-3 text-[13px] break-words', TONE[tone])}>
      <p className="flex flex-wrap items-center gap-x-2">
        {tone === 'busy' && <span aria-hidden className="inline-block h-2 w-2 animate-pulse rounded-full bg-blue" />}
        <span>{text}</span>
      </p>
      {detail && folded ? (
        <details className="mt-1 opacity-80">
          <summary className="cursor-pointer">Technical details</summary>
          <p className="mt-1 whitespace-pre-wrap">{detail}</p>
        </details>
      ) : detail ? <p className="mt-1 whitespace-pre-wrap opacity-80">{detail}</p> : null}
      {children}
    </div>
  )
}

function InstallStatus({ view, progress }: { view: InstallView; progress: NeoInstallProgress | null | undefined }) {
  if (view.kind === 'idle') return null
  if (view.kind === 'done') return <StatusLine tone="good" text={view.text} />
  if (view.kind === 'failed') return <StatusLine tone="bad" text={view.text} detail={view.detail} folded={view.folded} />
  if (view.kind === 'starting') return <StatusLine tone="busy" text={view.text} />
  const pct = view.total ? Math.min(100, Math.round(((view.index - 1) / view.total) * 100)) : 0
  const el = view.elapsedS !== null ? fmtDuration(view.elapsedS) : ''
  return (
    <StatusLine tone="busy" text={view.text}>
      <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-line" aria-hidden>
        <div className="h-full rounded-full bg-blue transition-all" style={{ width: `${pct}%` }} />
      </div>
      <p className="mt-1 text-2xs text-ink-muted">
        {view.total ? `Step ${view.index} of ${view.total}` : ''}{el ? ` · ${el} elapsed` : ''}
      </p>
      {view.kind === 'running' && (
        <ol className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-2xs">
          {stepList(progress).map(it => (
            <li key={it.key} className={clsx(
              it.state === 'done' && 'text-ink-muted',
              it.state === 'current' && 'font-medium text-ink',
              it.state === 'todo' && 'text-ink-muted opacity-60')}>
              {it.state === 'done' ? '✓ ' : it.state === 'current' ? '▸ ' : '○ '}{it.label}
            </li>
          ))}
        </ol>
      )}
    </StatusLine>
  )
}

function isSuper(role: string | null): boolean {
  return role === 'super_admin' || role === 'owner'
}

function errText(e: unknown): string {
  return e instanceof Error ? e.message : 'Request failed'
}

// ---------------------------------------------------------------------------
// Updates
// ---------------------------------------------------------------------------

export function NeoUpdatesPane() {
  const [data, setData] = useState<NeoUpdates | null>(null)
  const [busy, setBusy] = useState(false)
  const [check, setCheck] = useState<NeoCheckResult | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [windowDraft, setWindowDraft] = useState('')
  // live status: what this page saw while polling
  const [failures, setFailures] = useState(0)
  const [installTap, setInstallTap] = useState<number | null>(null)
  const [applyTap, setApplyTap] = useState<number | null>(null)
  const [restart, setRestart] = useState<RestartLive | null>(null)
  const [now, setNow] = useState(() => Date.now())
  const failuresRef = useRef(0)
  const versionAtStart = useRef<string | null>(null)

  const fetchData = useCallback(async (signal?: AbortSignal) => {
    const d = await getNeoUpdates(signal)
    setData(d)
    setWindowDraft(d.settings.update_window || '')
  }, [])
  const { role, error, setError, load } = useAdminPane(fetchData)
  const canEdit = isSuper(role)

  const act = async (fn: () => Promise<void>) => {
    setBusy(true)
    setNotice(null)
    try {
      await fn()
      setError(null)
    } catch (e) {
      setError(errText(e))
    } finally {
      setBusy(false)
    }
  }

  const save = (patch: Partial<NeoUpdateSettings>) => act(async () => {
    const r = await putNeoUpdateSettings(patch)
    setData(d => (d ? { ...d, settings: r.settings } : d))
    setWindowDraft(r.settings.update_window || '')
  })

  const s = data?.settings
  const st = data?.status
  const cur = data?.current
  const history = st?.history ?? []
  const hasFeed = !!(data?.client.enrolled || data?.has_feed)

  // --- live install / restart / security status -------------------------
  const prog = st?.progress ?? null
  const finishedMs = prog && !prog.active ? toMs(prog.finished_at ?? null) : null
  const tapPending = installTap !== null && !(finishedMs !== null && finishedMs >= installTap - 5000)
    && now - installTap < 30 * 60 * 1000
  const iView = installView(data, { failures, tappedAt: tapPending ? installTap : null }, now)
  const rLive: RestartView | null = data?.os_patch
    ? restartLiveView(restart, data.os_patch.last_reboot, data.os_patch.server, now) : null
  const sView: SecurityView = securityView(data?.os_patch?.last_apply, now, applyTap)
  const live = !!data && (installActive(data) || tapPending || failures > 0
    || rLive?.kind === 'going_offline' || rLive?.kind === 'offline'
    || sView.kind === 'requested' || sView.kind === 'running')

  useEffect(() => {
    if (!live) return
    if (versionAtStart.current === null) versionAtStart.current = cur?.version ?? st?.current_version ?? ''
    let stopped = false
    const tick = async () => {
      try {
        const d = await getNeoUpdates()
        if (stopped) return
        const wasDown = failuresRef.current > 0
        failuresRef.current = 0
        setFailures(0)
        setData(d)
        setRestart(r => (r ? { ...r, failures: 0 } : r))
        // Neo answered again after an install restarted it: load the new build.
        const v = d.current?.version ?? d.status?.current_version ?? ''
        if (wasDown && !restart && versionAtStart.current && v && v !== versionAtStart.current) {
          window.location.reload()
        }
      } catch {
        if (stopped) return
        // expected while Neo restarts: neutral, keep polling
        failuresRef.current += 1
        setFailures(failuresRef.current)
        setRestart(r => (r ? { ...r, failures: r.failures + 1, sawOffline: true } : r))
      } finally {
        if (!stopped) setNow(Date.now())
      }
    }
    const id = window.setInterval(() => { void tick() }, LIVE_POLL_MS)
    return () => { stopped = true; window.clearInterval(id) }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [live])
  useEffect(() => { if (!live) versionAtStart.current = null }, [live])

  return (
    <PaneShell
      title="Updates"
      blurb="Which Neo release this instance runs, how it updates, and whether it shares anonymized stats."
      role={role}
      error={error}
    >
      {data && s && (
        <>
          <section className={SECTION}>
            <h3 className="text-[15px] font-medium text-ink">Current version</h3>
            <dl className="mt-3 grid grid-cols-[9rem_1fr] gap-y-1.5 text-[13px]">
              <dt className="text-ink-muted">Version</dt>
              <dd className="text-ink">{cur?.version || st?.current_version
                ? shownVersion(cur?.version || st?.current_version, cur?.release_name)
                : cur?.release_name ? `Neo ${cur.release_name} (not a release install)` : 'not a release install'}</dd>
              <dt className="text-ink-muted">Commit</dt>
              <dd className="font-mono text-ink">{cur?.source_sha || '—'}</dd>
              <dt className="text-ink-muted">Channel</dt>
              <dd className="text-ink">{s.update_channel}</dd>
              <dt className="text-ink-muted">Enrolled in feed</dt>
              <dd className="text-ink">{data.client.enrolled ? 'yes' : data.has_feed ? 'not needed for an open feed' : 'no update feed is set up'}</dd>
              <dt className="text-ink-muted">Updater state</dt>
              <dd className="text-ink">{st?.state || '—'}</dd>
              <dt className="text-ink-muted">Last check</dt>
              <dd className="text-ink">{fmtWhen(st?.last_check_at)}</dd>
            </dl>
            {!data.installed_via_neo && (
              <p className="mt-3 text-2xs text-ink-muted">
                This server runs from a git checkout, so it updates through promotions rather
                than the release feed.
              </p>
            )}
            <div className="mt-4 flex flex-wrap items-center gap-2">
              <AccentButton accent="echo-deep" className="px-3 text-[13px]"
                disabled={busy || !canEdit || !hasFeed}
                onClick={() => act(async () => setCheck(await checkNeoUpdates()))}>
                Check now
              </AccentButton>
              <AccentButton accent="blue" className="px-3 text-[13px]"
                disabled={busy || !canEdit || !hasFeed || !data.installed_via_neo || !!data.pending_request || installActive(data)}
                onClick={() => act(async () => {
                  await installNeoUpdate()
                  setInstallTap(Date.now())
                  setNow(Date.now())
                  await load()
                })}>
                Install update
              </AccentButton>
              {!canEdit && <span className="text-2xs text-ink-muted">Super admins can check and install.</span>}
            </div>
            {!hasFeed && data.installed_via_neo && (
              <p className="mt-2 text-2xs text-ink-muted">
                No update feed is set up on this server, so Neo cannot look for or install new versions.
                To set one up, run the install command again on the server.
              </p>
            )}
            {data.pending_request && !prog?.active && failures === 0 && (
              <p className="mt-3 text-[13px] text-ink">
                Install requested by {data.pending_request.requested_by}, {fmtWhen(data.pending_request.requested_at)}.
                Waiting for the updater.
              </p>
            )}
            <InstallStatus view={iView} progress={prog} />
            {notice && <p className="mt-3 text-[13px] text-ink">{notice}</p>}
            {check && (
              <p className="mt-3 text-[13px] text-ink">
                {check.available
                  ? <>Update available on <b>{check.channel}</b>: {shownVersion(check.latest, check.latest_name)}{check.signed ? '' : ' (pointer unsigned)'}</>
                  : <>Up to date on <b>{check.channel}</b>{check.latest ? ` (${check.latest})` : ''}.</>}
                {check.changelog && <span className="mt-1 block whitespace-pre-wrap text-ink-muted">{check.changelog}</span>}
              </p>
            )}
          </section>

          {data.turn_firewall && <TurnFirewallSection fw={data.turn_firewall} />}
          {data.documents && !data.documents.on && (
            <p className="mt-3 rounded-lg border border-line bg-paper p-3 text-[13px] text-ink">
              ⚠ Office document previews are off: {data.documents.why || 'unknown'}.
            </p>
          )}

          {data.status?.app_units_problem && <AppUnitsProblem text={data.status.app_units_problem} />}

          {data.os_patch && (
            <OsPatchSection osp={data.os_patch} canEdit={canEdit} busy={busy} now={now}
              restartLive={rLive} security={sView}
              onApply={() => act(async () => {
                await applyNeoOsSecurity()
                setApplyTap(Date.now())
                setNow(Date.now())
                await load()
              })}
              onReboot={() => act(async () => {
                await rebootNeoServer()
                failuresRef.current = 0
                setRestart({ tappedAt: Date.now(), sawOffline: false, failures: 0 })
                setNow(Date.now())
              })}
              onReload={() => { void load() }} />
          )}

          <section className={SECTION}>
            <h3 className="text-[15px] font-medium text-ink">How updates install</h3>
            <div className="mt-3 flex flex-col gap-3 text-[13px]">
              <label className="flex items-center justify-between gap-3">
                <span className="text-ink">Mode</span>
                <select className="rounded-lg border border-line bg-paper px-3 py-1.5 text-ink"
                  value={s.update_mode} disabled={busy || !canEdit}
                  onChange={e => save({ update_mode: e.target.value as NeoUpdateSettings['update_mode'] })}>
                  <option value="manual">Manual — install when I press the button</option>
                  <option value="auto">Automatic — inside the window below</option>
                </select>
              </label>
              <label className="flex items-center justify-between gap-3">
                <span className="text-ink">Channel</span>
                <select className="rounded-lg border border-line bg-paper px-3 py-1.5 text-ink"
                  value={s.update_channel} disabled={busy || !canEdit}
                  onChange={e => save({ update_channel: e.target.value as NeoUpdateSettings['update_channel'] })}>
                  <option value="stable">stable</option>
                  <option value="beta">beta</option>
                </select>
              </label>
              <label className="flex items-center justify-between gap-3">
                <span className="text-ink">Window (server local time)</span>
                <span className="flex items-center gap-2">
                  <input className="w-36 rounded-lg border border-line bg-paper px-3 py-1.5 font-mono text-ink"
                    value={windowDraft} placeholder="02:00-05:00" disabled={busy || !canEdit}
                    onChange={e => setWindowDraft(e.target.value)} />
                  <AccentButton accent="echo-deep" size="xs" className="px-2 py-1"
                    disabled={busy || !canEdit || windowDraft === s.update_window}
                    onClick={() => save({ update_window: windowDraft.trim() })}>
                    Save
                  </AccentButton>
                </span>
              </label>
            </div>
          </section>

          <section className={SECTION}>
            <div className="flex items-start justify-between gap-4">
              <div>
                <h3 className="text-[15px] font-medium text-ink">Let Neo change itself</h3>
                <p className="mt-1 text-[13px] text-ink-muted">
                  Super admins can ask Neo to change its own code. Every change is tested and
                  goes live only after a super admin approves it. Neo puts the old version back
                  if it does not come up healthy. Changes stay on this server and are carried
                  over to new releases.
                </p>
              </div>
              <button type="button" role="switch" aria-checked={s.allow_neo_mods}
                aria-label="Let Neo change itself"
                disabled={busy || !canEdit}
                onClick={() => save({ allow_neo_mods: !s.allow_neo_mods })}
                className={clsx('relative mt-1 h-6 w-11 shrink-0 rounded-full transition-colors',
                  s.allow_neo_mods ? 'bg-echo' : 'bg-line2', (busy || !canEdit) && 'opacity-60')}>
                <span className={clsx('absolute top-0.5 h-5 w-5 rounded-full bg-paper shadow transition-all',
                  s.allow_neo_mods ? 'left-[22px]' : 'left-0.5')} />
              </button>
            </div>
            <p className="mt-2 text-2xs text-ink-muted">
              {s.allow_neo_mods
                ? 'On. Turning it off stops new changes; the next release then installs without the ones made here.'
                : 'Off. Neo runs each release exactly as published.'}
            </p>
          </section>

          {canEdit && s.allow_neo_mods && data.installed_via_neo && (
            <LocalChangesSection repo={s.upstream_repo ?? ''} busy={busy}
              onSaveRepo={upstream_repo => save({ upstream_repo })} />
          )}

          <section className={SECTION}>
            <h3 className="text-[15px] font-medium text-ink">Last result and rollbacks</h3>
            {st?.last_result ? (
              <p className={clsx('mt-2 text-[13px]', st.last_result.ok ? 'text-ink' : 'text-red-deep')}>
                {st.last_result.ok ? 'Succeeded' : 'Failed'}
                {st.last_result.version ? ` — ${shownVersion(st.last_result.version, st.release_names?.[st.last_result.version])}` : ''} at {fmtWhen(st.last_result.at)}
                {st.last_result.error ? `: ${st.last_result.error}` : ''}
              </p>
            ) : (
              <p className="mt-2 text-[13px] text-ink-muted">No update has run on this instance yet.</p>
            )}
            {history.length > 0 && (
              <table className="mt-3 w-full text-left text-[13px]">
                <thead className="text-2xs uppercase tracking-wide text-ink-muted">
                  <tr><th className="py-1">When</th><th>Version</th><th>Result</th></tr>
                </thead>
                <tbody>
                  {history.slice(0, 20).map((h, i) => (
                    <tr key={i} className="border-t border-line">
                      <td className="py-1.5 pr-3">{fmtWhen(h.at)}</td>
                      <td className="pr-3 font-mono">{h.version ? shownVersion(h.version, st?.release_names?.[h.version]) : '—'}</td>
                      <td className={clsx(h.rolled_back || h.result === 'failed' ? 'text-red-deep' : 'text-ink')}>
                        {h.rolled_back ? 'rolled back' : h.result || '—'}
                        {h.error ? ` (${h.error})` : ''}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>

          <section className={SECTION}>
            <div className="flex items-start justify-between gap-4">
              <div>
                <h3 className="text-[15px] font-medium text-ink">Share anonymized stats</h3>
                <p className="mt-1 text-[13px] text-ink-muted">{data.share_explainer.summary}</p>
              </div>
              <button type="button" role="switch" aria-checked={s.share_usage_stats}
                aria-label="Share anonymized stats"
                disabled={busy || !canEdit}
                onClick={() => save({ share_usage_stats: !s.share_usage_stats })}
                className={clsx('relative mt-1 h-6 w-11 shrink-0 rounded-full transition-colors',
                  s.share_usage_stats ? 'bg-echo' : 'bg-line2', (busy || !canEdit) && 'opacity-60')}>
                <span className={clsx('absolute top-0.5 h-5 w-5 rounded-full bg-paper shadow transition-all',
                  s.share_usage_stats ? 'left-[22px]' : 'left-0.5')} />
              </button>
            </div>
            <p className="mt-3 text-2xs font-semibold uppercase tracking-wide text-ink-muted">Exactly what is sent</p>
            <ul className="mt-1 flex flex-col gap-1 text-[13px]">
              {data.share_explainer.fields.map(f => (
                <li key={f.name}><span className="font-mono text-ink">{f.name}</span>
                  <span className="text-ink-muted"> — e.g. {f.example}</span></li>
              ))}
            </ul>
            <p className="mt-3 text-[13px] text-ink-muted">{data.share_explainer.off}</p>
            <p className="mt-1 text-2xs text-ink-muted">
              {s.share_usage_stats ? 'On — this instance reports the fields above.' : 'Off (default) — nothing is reported.'}
            </p>
          </section>
        </>
      )}
    </PaneShell>
  )
}

// ---------------------------------------------------------------------------
// Fleet (publisher only)
// ---------------------------------------------------------------------------

export function NeoFleetPane() {
  const [fleet, setFleet] = useState<NeoFleet | null>(null)
  const [off, setOff] = useState(false)
  const [busy, setBusy] = useState(false)
  const fetchData = useCallback(async (signal?: AbortSignal) => {
    try {
      setFleet(await listNeoInstallations(signal))
      setOff(false)
    } catch (e) {
      if ((e as { status?: number }).status === 404) { setOff(true); return }
      throw e
    }
  }, [])
  const { role, error, setError, load } = useAdminPane(fetchData)

  const toggle = async (id: string, revoked: boolean) => {
    setBusy(true)
    try {
      await revokeNeoInstallation(id, revoked)
      await load()
    } catch (e) {
      setError(errText(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <PaneShell title="Fleet"
      blurb="Instances that chose to share anonymized stats with this publisher. Everyone else is only a count."
      role={role} error={error}>
      {off && <PublisherOff />}
      {fleet && !off && (
        <>
          <section className={SECTION}>
            <p className="text-[13px] text-ink">
              <b>{fleet.sharing.length}</b> sharing · <b>{fleet.not_sharing_count}</b> not sharing ·{' '}
              {fleet.revoked_count} revoked · {fleet.total} enrolled
            </p>
            {fleet.sharing.length === 0 ? (
              <p className="mt-3 text-[13px] text-ink-muted">No instance is sharing stats.</p>
            ) : (
              <table className="mt-3 w-full text-left text-[13px]">
                <thead className="text-2xs uppercase tracking-wide text-ink-muted">
                  <tr><th className="py-1">Instance</th><th>Channel</th><th>Version</th><th>Health</th><th>Last update</th><th>Last seen</th></tr>
                </thead>
                <tbody>
                  {fleet.sharing.map(i => (
                    <tr key={i.instance_id} className="border-t border-line">
                      <td className="py-1.5 font-mono">{i.instance_id}</td>
                      <td>{i.channel}</td>
                      <td className="font-mono">{i.version || '—'}</td>
                      <td>{i.health || '—'}</td>
                      <td>{i.last_update_result || '—'}</td>
                      <td>{fmtWhen(i.last_seen)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>
          {isSuper(role) && fleet.installations.length > 0 && (
            <section className={SECTION}>
              <h3 className="text-[15px] font-medium text-ink">Access</h3>
              <p className="mt-1 text-[13px] text-ink-muted">
                A revoked instance gets 403 on every feed request until you restore it.
              </p>
              <ul className="mt-3 flex flex-col gap-1.5 text-[13px]">
                {fleet.installations.map(i => (
                  <li key={i.instance_id} className="flex items-center justify-between gap-3">
                    <span><span className="font-mono">{i.instance_id}</span>
                      <span className="text-ink-muted"> · {i.channel} · enrolled {fmtWhen(i.created_at)}</span></span>
                    <AccentButton accent={i.revoked ? 'echo-deep' : 'red'} size="xs" className="px-2 py-0.5"
                      disabled={busy} onClick={() => toggle(i.instance_id, !i.revoked)}>
                      {i.revoked ? 'Restore' : 'Revoke'}
                    </AccentButton>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </>
      )}
    </PaneShell>
  )
}

// ---------------------------------------------------------------------------
// Invites (publisher only)
// ---------------------------------------------------------------------------

export function NeoInvitesPane() {
  const [invites, setInvites] = useState<NeoInvite[] | null>(null)
  const [off, setOff] = useState(false)
  const [busy, setBusy] = useState(false)
  const [channel, setChannel] = useState('stable')
  const [ttl, setTtl] = useState<NeoInviteTtlHours>(168)
  const [inviteEmail, setInviteEmail] = useState('')
  const [fresh, setFresh] = useState<{
    code: string | null; email: string | null; channel: string; expires_at: number
    install_command: string | null
  } | null>(null)
  const fetchData = useCallback(async (signal?: AbortSignal) => {
    try {
      setInvites((await listNeoInvites(signal)).invites)
      setOff(false)
    } catch (e) {
      if ((e as { status?: number }).status === 404) { setOff(true); return }
      throw e
    }
  }, [])
  const { role, error, setError, load } = useAdminPane(fetchData)
  const canEdit = isSuper(role)

  const act = async (fn: () => Promise<void>) => {
    setBusy(true)
    try {
      await fn()
      await load()
    } catch (e) {
      setError(errText(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <PaneShell title="Invites"
      blurb="An invite enrolls one new instance in this publisher's update feed. Invite by email and the new admin types only their address."
      role={role} error={error}>
      {off && <PublisherOff />}
      {invites && !off && (
        <>
          <section className={SECTION}>
            <h3 className="text-[15px] font-medium text-ink">Create an invite</h3>
            <div className="mt-3 flex flex-wrap items-center gap-2">
              <input type="email" aria-label="Invitee email" placeholder="admin@their-org.example (optional)"
                className="min-w-[16rem] flex-1 rounded-lg border border-line bg-paper px-3 py-1.5 text-[13px] text-ink"
                value={inviteEmail} disabled={busy || !canEdit} autoComplete="off"
                onChange={e => setInviteEmail(e.target.value)} />
              <select className="rounded-lg border border-line bg-paper px-3 py-1.5 text-[13px] text-ink"
                value={channel} disabled={busy || !canEdit} onChange={e => setChannel(e.target.value)}>
                <option value="stable">stable</option>
                <option value="beta">beta</option>
              </select>
              <select aria-label="Invite expires after"
                className="rounded-lg border border-line bg-paper px-3 py-1.5 text-[13px] text-ink"
                value={ttl} disabled={busy || !canEdit}
                onChange={e => setTtl(Number(e.target.value) as NeoInviteTtlHours)}>
                {NEO_INVITE_TTL_HOURS.map(h => (
                  <option key={h} value={h}>expires in {TTL_LABEL[h]}</option>
                ))}
              </select>
              <AccentButton accent="echo-deep" className="px-3 text-[13px]" disabled={busy || !canEdit}
                onClick={() => act(async () => {
                  setFresh(await createNeoInvite(channel, ttl, inviteEmail))
                  setInviteEmail('')
                })}>
                Create invite
              </AccentButton>
            </div>
            {!canEdit && isAdminRole(role) && (
              <p className="mt-2 text-2xs text-ink-muted">Only super admins can create invites.</p>
            )}
            {fresh && (
              <div className="mt-4 rounded-lg border border-echo/40 bg-echo-soft/30 p-3">
                {fresh.email ? (
                  <p className="text-[13px] text-ink">
                    Invite ready for <b>{fresh.email}</b>. There is no code: on the new machine they
                    run the command below and type that exact address when it asks. Setup then
                    finishes from a link emailed to them.
                  </p>
                ) : (
                  <>
                    <p className="text-[13px] text-ink">
                      Copy this code now. It is shown <b>once</b> and only its hash is stored.
                    </p>
                    <p className="mt-2 select-all break-all font-mono text-[14px] text-ink">{fresh.code}</p>
                  </>
                )}
                <p className="mt-1 text-2xs text-ink-muted">
                  Channel {fresh.channel} · expires {fmtWhen(fresh.expires_at)} · single use
                </p>
                {fresh.install_command ? (
                  <>
                    <p className="mt-3 text-[13px] text-ink">
                      {fresh.email
                        ? 'Send them this command for the new Ubuntu machine:'
                        : 'On the new Ubuntu machine, run this. It asks for an email address; pass the code with NEO_INVITE=... or --invite-file, never on the command line:'}
                    </p>
                    <pre className="mt-1 select-all whitespace-pre-wrap break-all rounded-md bg-paper p-2 font-mono text-[12px] text-ink">
                      {fresh.install_command}
                    </pre>
                    <button type="button" className="mt-1 text-2xs text-ink-muted underline"
                      onClick={() => { void navigator.clipboard?.writeText(fresh.install_command as string) }}>
                      Copy command
                    </button>
                  </>
                ) : (
                  <p className="mt-3 text-2xs text-ink-muted">
                    No feed host is configured, so there is no one-line install command yet.
                  </p>
                )}
                <button type="button" className="mt-2 text-2xs text-ink-muted underline"
                  onClick={() => setFresh(null)}>{fresh.email ? 'Done, hide' : "I've copied it, hide"}</button>
              </div>
            )}
          </section>
          <section className={SECTION}>
            <h3 className="text-[15px] font-medium text-ink">Invites</h3>
            {invites.length === 0 ? (
              <p className="mt-2 text-[13px] text-ink-muted">No invites yet.</p>
            ) : (
              <table className="mt-3 w-full text-left text-[13px]">
                <thead className="text-2xs uppercase tracking-wide text-ink-muted">
                  <tr><th className="py-1">#</th><th>For</th><th>Channel</th><th>Status</th><th>Created</th><th>Expires</th><th /></tr>
                </thead>
                <tbody>
                  {invites.map(i => (
                    <tr key={i.id} className="border-t border-line">
                      <td className="py-1.5">{i.id}</td>
                      <td>{i.email || <span className="text-ink-muted">code</span>}</td>
                      <td>{i.channel}</td>
                      <td>{i.status}{i.instance_id ? ` → ${i.instance_id}` : ''}</td>
                      <td>{fmtWhen(i.created_at)} <span className="text-ink-muted">by {i.created_by}</span></td>
                      <td>{fmtWhen(i.expires_at)}</td>
                      <td className="text-right">
                        {i.status === 'open' && canEdit && (
                          <AccentButton accent="red" size="xs" className="px-2 py-0.5" disabled={busy}
                            onClick={() => act(async () => { await revokeNeoInvite(i.id) })}>
                            Revoke
                          </AccentButton>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>
        </>
      )}
    </PaneShell>
  )
}

const TTL_LABEL: Record<NeoInviteTtlHours, string> = { 24: '24 hours', 168: '7 days', 336: '14 days' }

// ---------------------------------------------------------------------------
// Releases (publisher only): cut a beta from a commit, promote beta -> stable
// ---------------------------------------------------------------------------

export function NeoReleasesPane() {
  const [rel, setRel] = useState<NeoReleases | null>(null)
  const [off, setOff] = useState(false)
  const [busy, setBusy] = useState(false)
  const [sha, setSha] = useState('')
  const [notice, setNotice] = useState<string | null>(null)
  const fetchData = useCallback(async (signal?: AbortSignal) => {
    try {
      setRel(await getNeoReleases(signal))
      setOff(false)
    } catch (e) {
      if ((e as { status?: number }).status === 404) { setOff(true); return }
      throw e
    }
  }, [])
  const { role, error, setError, load } = useAdminPane(fetchData)

  // The job THIS page's tap started: when it finishes, its outcome line stays
  // until the next action (Avery: "It should instantly show the
  // status of working").
  const [mine, setMine] = useState<string | null>(null)
  const run = async (fn: () => Promise<{ job: string }>) => {
    setBusy(true)
    setNotice(null)
    setMine(null)
    try {
      const r = await fn()
      setMine(r.job)
      await load()
    } catch (e) {
      if ((e as ApiError).code === 'already_running') {
        // Not an error: something is already working. Show it, refresh.
        setNotice(errText(e))
        await load()
      } else {
        setError(errText(e))
      }
    } finally {
      setBusy(false)
    }
  }

  // While a job is queued/running, re-read every 2s so the page tracks the
  // back end: working -> done (green) or failed (red) within seconds.
  const active = rel ? newestActive(rel.jobs) : null
  useEffect(() => {
    if (!active) return
    const t = window.setInterval(() => { void load() }, 2000)
    return () => window.clearInterval(t)
  }, [active?.id, load]) // eslint-disable-line react-hooks/exhaustive-deps
  const mineJob = mine ? rel?.jobs.find(j => j.id === mine) ?? null : null
  const mineDone = mineJob && mineJob.state === 'done' ? mineJob : null

  const g = rel?.gates
  // Both buttons stay off while ANY job is in flight, not just during the
  // HTTP request: two taps used to queue two publishes.
  const canAct = isSuper(role) && !!g?.ready && !busy && !active
  // "Fix with Neo": one tap opens a new thread seeded with the refusal, so
  // nobody has to retype file names into a chat.
  const { start: startTask, busy: starting, error: fixError } = useStartNeoTask()
  const fixWithNeo = (job: NeoReleaseJob) =>
    startTask(`fix-${job.id}`, releaseFixPrompt(job, rel?.channels.beta?.version ?? null),
      `Fix ${job.action === 'publish-stable' ? 'publish' : 'build'} ${job.id}`)
  return (
    <PaneShell title="Releases"
      blurb="Build, sign and publish Neo releases. A build refuses to ship while the leak gate has blocking hits."
      role={role} error={error}>
      {off && <PublisherOff />}
      {rel && g && !off && (
        <>
          <ReleaseSummary rel={rel} onFix={fixWithNeo} fixing={!!starting} canFix={isSuper(role)} fixError={fixError} />
          {active && <ActiveJobBanner j={active} />}
          {!active && mineDone && (
            <p role="status" className="flex items-center gap-1.5 text-[13px] font-medium text-green-700 dark:text-green-400">
              <CheckCircle size={16} weight="fill" className="shrink-0" /> {successLine(mineDone)}
            </p>
          )}
          {notice && <p className="text-[13px] text-ink">{notice}</p>}
          <ReadyToRelease rel={rel} canAct={isSuper(role) && canAct} onCut={sha => run(() => cutNeoBeta(sha))}>
            {active && (
              <p className="mt-2 text-[12.5px] text-ink-muted">
                Disabled while {active.action === 'publish-stable' ? 'a publish'
                  : active.action === 'sync-desktop' ? 'a desktop app update' : 'a build'} is in progress.
              </p>
            )}
            {isSuper(role) && (
              <details className="mt-3 text-[13px]">
                <summary className="cursor-pointer text-ink-muted">Advanced: build a specific commit</summary>
                <p className="mt-1 text-[13px] text-ink-muted">
                  Builds the commit, runs the leak gate, signs and publishes to the beta channel.
                </p>
                <div className="mt-2 flex items-center gap-2">
                  <input value={sha} onChange={e => setSha(e.target.value.trim())} placeholder="commit sha"
                    className="w-64 rounded border border-line bg-paper px-2 py-1 font-mono text-[13px]" />
                  <AccentButton accent="echo-deep" size="xs" className="px-2 py-0.5"
                    disabled={!canAct || !/^[0-9a-f]{7,40}$/i.test(sha)}
                    onClick={() => run(() => cutNeoBeta(sha))}>
                    Cut beta
                  </AccentButton>
                </div>
              </details>
            )}
          </ReadyToRelease>
          {isSuper(role) && g.publisher_enabled && <AutoReleaseSection ready={g.ready} className={SECTION} />}
          <ChannelTable rel={rel} canAct={canAct} onPublish={v => run(() => publishNeoStable(v))} />
          <RecentBuilds rel={rel} canAct={canAct} onPublish={v => run(() => publishNeoStable(v))} />
          {rel.desktop && (
            <DesktopAppSection d={rel.desktop} isSuper={isSuper(role)} canAct={canAct}
              onSync={() => run(() => syncNeoDesktop())} />
          )}
          <section className={SECTION}>
            <h3 className="text-[15px] font-medium text-ink">Gates</h3>
            <ul className="mt-2 text-[13px] text-ink">
              <li>Publisher mode: <b>{g.publisher_enabled ? 'on' : 'off'}</b></li>
              <li>Signing key (vault, <span className="font-mono">{g.signing_key_label}</span>):{' '}
                <b>{g.signing_key_present ? 'present' : 'missing'}</b></li>
            </ul>
            {!g.ready && (
              <p className="mt-2 text-[13px] text-ink-muted">Cutting and publishing stay disabled until both are in place.</p>
            )}
          </section>
          {isSuper(role) && g.publisher_enabled && <SigningKeySection onChange={load} />}
          <section className={SECTION}>
            <h3 className="text-[15px] font-medium text-ink">One-line installer</h3>
            {rel.bootstrap?.present ? (
              <>
                <p className="mt-1 text-[13px] text-ink-muted">
                  Emitted with every publish. Read these out to whoever installs, or have them
                  download install.sh, check its sha256, then run it.
                </p>
                <ul className="mt-2 text-[13px] text-ink">
                  <li>sha256: <span className="select-all break-all font-mono">{rel.bootstrap.sha256}</span>
                    {rel.bootstrap.consistent === false && (
                      <b className="ml-2 text-red-600">does not match the published checksum</b>
                    )}</li>
                  <li>Publisher key: <span className="select-all font-mono">{rel.bootstrap.fingerprint || '—'}</span></li>
                  <li>Feed: <span className="font-mono">{rel.bootstrap.feed_url || '—'}</span></li>
                  <li>Emitted: {fmtWhen(rel.bootstrap.emitted_at)}</li>
                </ul>
                {rel.bootstrap.install_command && (
                  <pre className="mt-2 select-all whitespace-pre-wrap break-all rounded-md border border-line bg-paper p-2 font-mono text-[12px] text-ink">
                    {rel.bootstrap.install_command}
                  </pre>
                )}
              </>
            ) : (
              <p className="mt-1 text-[13px] text-ink-muted">
                Not emitted yet. It is written on the next publish once a feed host is set.
              </p>
            )}
          </section>
          <section className={SECTION}>
            <h3 className="text-[15px] font-medium text-ink">Activity</h3>
            <ReleaseTimeline jobs={rel.jobs} />
          </section>
          {rel.artifacts.length > 0 && (
            <section className={SECTION}>
              <h3 className="text-[15px] font-medium text-ink">Built artifacts</h3>
              <ul className="mt-2 flex flex-col gap-1 text-[13px]">
                {rel.artifacts.map(a => (
                  <li key={a.version}>
                    <span className="font-mono">{shownVersion(a.version, a.release_name)}</span>
                    <span className="text-ink-muted"> · {a.source_sha ? a.source_sha.slice(0, 10) : '—'} ·{' '}
                      leak hits {a.leakcheck ?? '—'} · {fmtWhen(a.built_at)}</span>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </>
      )}
    </PaneShell>
  )
}

// ---------------------------------------------------------------------------
// The desktop app THIS server serves to its own devices. It follows
// stable automatically after every Publish to stable; the button is for the
// first catch-up and for a retry after a failed update.
// ---------------------------------------------------------------------------

export function DesktopAppSection({ d, isSuper: sup, canAct, onSync }: {
  d: NeoDesktopStatus; isSuper: boolean; canAct: boolean; onSync: () => void
}) {
  const last = d.last_sync
  const lastFailed = !!last && (last.state === 'failed' || last.desktop_local?.state === 'failed')
  return (
    <section className={SECTION} aria-label="Desktop app">
      <h3 className="text-[15px] font-medium text-ink">Desktop app</h3>
      <p className="mt-1 text-[13px] text-ink" data-testid="desktop-versions">
        Desktop app on this server: <b className="font-mono">{d.served || 'none'}</b>
        {' · '}in stable: <b className="font-mono">{d.stable || '—'}</b>
      </p>
      {d.differs && d.update_available && (
        <p role="alert" className="mt-1 flex items-start gap-1.5 text-[13px] text-amber-deep">
          <Warning size={14} weight="bold" className="mt-0.5 shrink-0" />
          Devices attached to this server are not getting the stable desktop app yet.
        </p>
      )}
      {d.differs && !d.update_available && (
        <p className="mt-1 text-[12.5px] text-ink-muted" data-testid="desktop-ahead">
          This server serves a newer desktop app than stable (from a promotion); it is never downgraded.
        </p>
      )}
      <p className="mt-1 text-[12.5px] text-ink-muted">
        Updated automatically after each Publish to stable, and after a promotion that ships a newer desktop app.
      </p>
      {last?.desktop_summary && (
        <p className={clsx('mt-1 text-[12.5px]', lastFailed ? 'text-red-600' : 'text-ink-muted')}>
          Last update: {last.desktop_summary}
        </p>
      )}
      {sup && (
        <AccentButton accent="echo-deep" size="xs" className="mt-2 px-2 py-0.5"
          disabled={!canAct} onClick={onSync}>
          Update desktop app from stable
        </AccentButton>
      )}
    </section>
  )
}

// ---------------------------------------------------------------------------
// Signing key: generated on the server straight into the vault. This page only
// ever sees the PUBLIC key; the private key leaves only as an encrypted backup.
// ---------------------------------------------------------------------------

function saveBlob(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = name
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

function KeyRow({ k, label }: { k: NeoSigningKey; label: string }) {
  return (
    <div className="mt-3 rounded border border-line p-3">
      <div className="flex flex-wrap items-center gap-2 text-[13px]">
        <b>{label}</b>
        <span className="font-mono">{k.fingerprint}</span>
        <span className="text-ink-muted">· made {fmtWhen(k.created_at)}{k.created_by ? ` by ${k.created_by}` : ''}</span>
        {k.status !== 'retired' && (
          <a className="text-echo-deep underline" href={neoPublicKeyUrl(k.status === 'next' ? 'next' : 'active')}>
            Download public key
          </a>
        )}
      </div>
      {k.status !== 'retired' && (
        <p className="mt-1 text-2xs text-ink-muted">
          Backup: {k.backup_downloaded_at
            ? `downloaded ${fmtWhen(k.backup_downloaded_at)}${k.backup_downloaded_by ? ` by ${k.backup_downloaded_by}` : ''}`
            : 'not yet downloaded'}
        </p>
      )}
      <pre className="mt-2 overflow-x-auto rounded bg-ink/5 p-2 font-mono text-2xs text-ink">{k.public_key}</pre>
    </div>
  )
}

function SigningKeySection({ onChange }: { onChange: () => Promise<void> | void }) {
  const [st, setSt] = useState<NeoSigningKeyState | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [pass, setPass] = useState('')
  const [pass2, setPass2] = useState('')
  const [which, setWhich] = useState<'active' | 'next'>('active')
  const [again, setAgain] = useState(false)
  const [backupErr, setBackupErr] = useState<string | null>(null)

  const refresh = useCallback(async () => {
    try { setSt(await getNeoSigningKey()); setErr(null) } catch (e) { setErr(errText(e)) }
  }, [])
  useEffect(() => { void refresh() }, [refresh])

  const act = async (a: NeoSigningKeyAction, confirmText?: string) => {
    if (confirmText && !window.confirm(confirmText)) return
    setBusy(true)
    try { setSt(await neoSigningKeyAction(a)); setErr(null); await onChange() } catch (e) { setErr(errText(e)) }
    finally { setBusy(false) }
  }

  const backup = async () => {
    setBusy(true); setBackupErr(null)
    try {
      const blob = await downloadNeoKeyBackup(pass, which, again)
      const k = which === 'next' ? st?.key.next : st?.key.active
      saveBlob(blob, `neo-signing-key-${(k?.fingerprint || 'key').replace('ed25519:', '')}.backup.json`)
      setPass(''); setPass2(''); setAgain(false); setErr(null)
      await refresh()
    } catch (e) {
      const code = (e as { code?: string }).code
      setBackupErr(code === 'already_downloaded'
        ? 'A backup of this key was already downloaded. Tick "make another copy" to download again.'
        : errText(e))
    } finally { setBusy(false) }
  }

  const k = st?.key
  const missing = 12 - [...pass].length // characters, counted as the server counts them
  const passOk = missing <= 0 && pass === pass2
  const passHint = missing > 0 ? `${missing} more character${missing === 1 ? '' : 's'} needed`
    : passOk ? 'Ready to download' : pass2 ? 'The two do not match' : 'Type the same passphrase in the second box'
  return (
    <section className={SECTION}>
      <h3 className="text-[15px] font-medium text-ink">Signing key</h3>
      <p className="mt-1 text-[13px] text-ink-muted">
        An ed25519 key generated on this server and kept in the org vault. It is never shown and never
        written to disk outside the vault; only the public key and its fingerprint appear here.
      </p>
      {err && <p className="mt-2 text-[13px] text-red-deep">{err}</p>}
      {k && !k.vault_provisioned && (
        <p className="mt-2 text-[13px] text-ink-muted">The credential vault is not provisioned on this server.</p>
      )}
      {k?.error && <p className="mt-2 text-[13px] text-red-deep">{k.error}</p>}
      {k && k.vault_provisioned && !k.active && !k.next && (
        <div className="mt-3">
          <AccentButton accent="echo-deep" size="xs" className="px-2 py-0.5" disabled={busy}
            onClick={() => act('generate')}>Generate signing key</AccentButton>
        </div>
      )}
      {k?.active && <KeyRow k={k.active} label="Active" />}
      {k?.next && <KeyRow k={k.next} label="Next (rotation in progress)" />}
      {k?.active && (
        <div className="mt-3 flex flex-wrap gap-2">
          {!k.next ? (
            <AccentButton accent="echo-deep" size="xs" className="px-2 py-0.5" disabled={busy}
              onClick={() => act('rotate/start', 'Start a key rotation? A new key is made now; the current key keeps signing, and every release published from now on announces both public keys. The change itself cannot be finished yet: installed servers do not take a new key.')}>
              Start rotation
            </AccentButton>
          ) : (
            <>
              <AccentButton accent="echo-deep" size="xs" className="px-2 py-0.5" disabled={busy}
                onClick={() => act('rotate/cancel', 'Cancel the rotation and delete the new key?')}>
                Cancel rotation
              </AccentButton>
            </>
          )}
        </div>
      )}
      {k?.active && k.next && (
        <p className="mt-2 text-[13px] text-ink-muted">
          The change of key cannot be finished yet: installed servers trust only the key they were installed
          with and would refuse every later update. The current key keeps signing.
        </p>
      )}
      {(k?.active || k?.next) && (
        <div className="mt-4">
          <h4 className="text-[13px] font-medium text-ink">Encrypted backup</h4>
          <p className="mt-1 text-2xs text-ink-muted">
            Type a passphrase (12+ characters). The key is encrypted with it (scrypt + AES-GCM) and downloaded
            once. Keep the passphrase somewhere other than the file. Restore with{' '}
            <span className="font-mono">tools/neo_release.py decrypt-backup</span>.
          </p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            {k?.next && (
              <select value={which} onChange={e => setWhich(e.target.value as 'active' | 'next')}
                className="rounded border border-line bg-paper px-2 py-1 text-[13px]">
                <option value="active">active key</option>
                <option value="next">next key</option>
              </select>
            )}
            <input type="password" autoComplete="new-password" value={pass} onChange={e => setPass(e.target.value)}
              placeholder="passphrase" aria-describedby="key-backup-hint" className="w-48 rounded border border-line bg-paper px-2 py-1 text-[13px]" />
            <input type="password" autoComplete="new-password" value={pass2} onChange={e => setPass2(e.target.value)}
              placeholder="repeat passphrase" aria-describedby="key-backup-hint" className="w-48 rounded border border-line bg-paper px-2 py-1 text-[13px]" />
            <label className="flex items-center gap-1 text-2xs text-ink-muted">
              <input type="checkbox" checked={again} onChange={e => setAgain(e.target.checked)} /> make another copy
            </label>
            <AccentButton accent="echo-deep" size="xs" className="px-2 py-0.5" disabled={busy || !passOk}
              onClick={backup}>Download backup</AccentButton>
          </div>
          <p id="key-backup-hint" role="status" className="mt-1 text-2xs text-ink-muted">{passHint}</p>
          {backupErr && <p role="alert" className="mt-1 text-[13px] text-red-deep">{backupErr}</p>}
        </div>
      )}
      {k && k.retired.length > 0 && (
        <details className="mt-4 text-[13px]">
          <summary className="cursor-pointer text-ink-muted">Retired keys ({k.retired.length}), kept for verification</summary>
          {k.retired.map(r => <KeyRow key={r.fingerprint} k={r} label={`Retired ${fmtWhen(r.retired_at)}`} />)}
        </details>
      )}
      {st && st.audit.length > 0 && (
        <details className="mt-4 text-[13px]">
          <summary className="cursor-pointer text-ink-muted">Key audit log</summary>
          <ul className="mt-1 flex flex-col gap-0.5 text-2xs text-ink-muted">
            {st.audit.map((a, i) => (
              <li key={i}>{fmtWhen(a.ts)} · {a.action} · {a.by}{a.fingerprint ? ` · ${a.fingerprint}` : ''}</li>
            ))}
          </ul>
        </details>
      )}
    </section>
  )
}

function PublisherOff() {
  return (
    <section className={SECTION}>
      <p className="text-[13px] text-ink-muted">
        Publisher mode is off on this instance (org setting <span className="font-mono">publisher_enabled</span>).
      </p>
    </section>
  )
}

// ---------------------------------------------------------------------------
// Server security updates (Ubuntu unattended-upgrades)
// ---------------------------------------------------------------------------

const LOCAL_TZ = Intl.DateTimeFormat().resolvedOptions().timeZone || 'America/Los_Angeles'

/** "23:00" today, or tomorrow if that time already passed: always inside 24h. */
function nextAt(hhmm: string): number {
  const [h, m] = hhmm.split(':').map(Number)
  const d = new Date()
  d.setHours(h, m, 0, 0)
  if (d.getTime() <= Date.now()) d.setDate(d.getDate() + 1)
  return Math.floor(d.getTime() / 1000)
}

function OsScheduleBlock({ sched, canEdit, onSaved }: {
  sched: NeoOsSchedule | undefined; canEdit: boolean; onSaved: () => void
}) {
  const [onceTime, setOnceTime] = useState('23:00')
  const [onceRestart, setOnceRestart] = useState(true)
  const [dTime, setDTime] = useState(sched?.daily?.time ?? '23:00')
  const [dRestart, setDRestart] = useState(sched?.daily?.auto_restart ?? true)
  const [err, setErr] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const save = async (body: Parameters<typeof putNeoOsSchedule>[0]) => {
    setSaving(true); setErr(null)
    try { await putNeoOsSchedule(body); onSaved() } catch (e) { setErr(errText(e)) } finally { setSaving(false) }
  }
  const once = sched?.once
  const daily = sched?.daily
  const off = saving || !canEdit
  return (
    <div className="mt-4 flex flex-col gap-3 rounded-lg border border-line bg-paper p-3 text-[13px] text-ink">
      <div>
        <p className="font-medium">Schedule it</p>
        {once ? (
          <p className="mt-1">
            Runs once at <b>{fmtWhen(once.at)}</b>{once.restart ? ', then restarts if a fix needs it' : ' (no restart)'}.{' '}
            <button type="button" className="underline" disabled={off} onClick={() => save({ once: null })}>Cancel</button>
          </p>
        ) : (
          <div className="mt-1 flex flex-wrap items-center gap-2">
            <span className="text-ink-muted">Install pending fixes once at</span>
            <input type="time" value={onceTime} onChange={e => setOnceTime(e.target.value)} disabled={off}
              className="rounded border border-line bg-paper px-1.5 py-0.5" />
            <label className="flex items-center gap-1">
              <input type="checkbox" checked={onceRestart} onChange={e => setOnceRestart(e.target.checked)} disabled={off} />
              restart if needed
            </label>
            <AccentButton className="px-3 text-[13px]" disabled={off || !onceTime}
              onClick={() => save({ once: { at: nextAt(onceTime), restart: onceRestart } })}>
              Schedule
            </AccentButton>
          </div>
        )}
      </div>
      <div>
        <p className="font-medium">Every day</p>
        <div className="mt-1 flex flex-wrap items-center gap-2">
          <span className="text-ink-muted">When a security fix is waiting, install it at</span>
          <input type="time" value={dTime} onChange={e => setDTime(e.target.value)} disabled={off}
            className="rounded border border-line bg-paper px-1.5 py-0.5" />
          <label className="flex items-center gap-1">
            <input type="checkbox" checked={dRestart} onChange={e => setDRestart(e.target.checked)} disabled={off} />
            and restart automatically when a fix needs it
          </label>
          <AccentButton accent="blue" className="px-3 text-[13px]" disabled={off || !dTime}
            onClick={() => save({ daily: { enabled: true, time: dTime, tz: LOCAL_TZ, auto_restart: dRestart } })}>
            {daily?.enabled ? 'Update' : 'Turn on'}
          </AccentButton>
          {daily?.enabled && (
            <button type="button" className="underline" disabled={off} onClick={() => save({ daily: null })}>Turn off</button>
          )}
        </div>
        <p className="mt-1 text-2xs text-ink-muted">
          {daily?.enabled
            ? <>On: daily at {daily.time} ({daily.tz}){daily.auto_restart ? ', restarting when needed' : ', no automatic restart'}. Next check {fmtWhen(sched?.next_daily_at)}. Nothing waiting means nothing runs.</>
            : 'Off. Ubuntu still installs fixes on its own daily timer, but never restarts the server.'}
        </p>
      </div>
      {sched?.last_fired && (
        <p className="text-2xs text-ink-muted">
          Last scheduled run: {fmtWhen(sched.last_fired.at)}, {sched.last_fired.action ?? sched.last_fired.why ?? 'queued'}.
        </p>
      )}
      {sched?.last_error && (
        <p className="text-2xs text-ink">⚠ Scheduled {sched.last_error.action} could not be queued: {sched.last_error.error}</p>
      )}
      {err && <p className="text-2xs text-ink">⚠ {err}</p>}
    </div>
  )
}

export function TurnFirewallSection({ fw }: { fw: NeoTurnFirewall }) {
  return (
    <section className={SECTION}>
      <h3 className="text-[15px] font-medium text-ink">Tasks and your inner network</h3>
      <p className="mt-1 text-2xs text-ink-muted">
        A firewall on this server keeps tasks away from private addresses, other programs on the server and
        the cloud's metadata address. The internet stays open to them.
      </p>
      {fw.on ? (
        <dl className="mt-3 grid grid-cols-[11rem_1fr] gap-y-1.5 text-[13px]">
          <dt className="text-ink-muted">Firewall</dt>
          <dd className="text-ink">on</dd>
          <dt className="text-ink-muted">Opened by an administrator</dt>
          <dd className="text-ink">{fw.allowed?.length ? fw.allowed.join(', ') : 'nothing'}</dd>
          <dt className="text-ink-muted">Refused on this server</dt>
          <dd className="text-ink">{fw.refused_ports?.length ? `ports ${fw.refused_ports.join(', ')}` : 'no other program listens now'}</dd>
          {fw.own_ports && <>
            <dt className="text-ink-muted">For a task's test server</dt>
            <dd className="text-ink">ports {fw.own_ports[0]} to {fw.own_ports[1]}, each member a separate part</dd>
          </>}
        </dl>
      ) : (
        <p className="mt-3 rounded-lg border border-line bg-paper p-3 text-[13px] text-ink">
          ⚠ Not on: {fw.why || 'unknown'}. Tasks can reach this server's inner network.
        </p>
      )}
      {fw.on && !!fw.problems?.length && (
        <ul className="mt-3 flex flex-col gap-1 rounded-lg border border-line bg-paper p-3 text-[13px] text-ink">
          {fw.problems.map(p => <li key={p}>⚠ {p}</li>)}
        </ul>
      )}
      <p className="mt-2 text-2xs text-ink-muted">
        To open an inner address, a server administrator sets NEO_TURN_INNER_ALLOW in neo.env, for example 10.0.0.5:443.
      </p>
    </section>
  )
}

export function AppUnitsProblem({ text }: { text: string }) {
  return (
    <section className={SECTION}>
      <h3 className="text-[15px] font-medium text-ink">Apps that run as a service</h3>
      <p className="mt-3 text-[13px] text-ink">
        ⚠ Neo could not bring some of them up to date with this version, so they keep an older protection.
        It tries again every hour.
      </p>
      <ul className="mt-3 flex flex-col gap-1 rounded-lg border border-line bg-paper p-3 text-[13px] text-ink">
        {text.split('\n').map(p => <li key={p}>{p}</li>)}
      </ul>
    </section>
  )
}

function OsPatchSection({ osp, canEdit, busy, now, restartLive, security, onApply, onReboot, onReload }: {
  osp: NeoOsPatch; canEdit: boolean; busy: boolean; onApply: () => void; onReboot: () => void
  onReload: () => void; now: number; restartLive: RestartView | null; security: SecurityView
}) {
  if (!osp.supported) {
    return (
      <section className={SECTION}>
        <h3 className="text-[15px] font-medium text-ink">Server security updates</h3>
        <p className="mt-2 text-[13px] text-ink-muted">Not available here: {osp.reason || 'unknown'}.</p>
      </section>
    )
  }
  const problems = osp.problems ?? []
  const pending = osp.security_pending ?? 0
  const au = osp.auto_updates
  const la = osp.last_apply
  const lr = osp.last_reboot
  const lastRestart = restartView(lr, now)
  const upText = serverUpText(osp.server, now)
  const restartBusy = restartLive?.kind === 'going_offline' || restartLive?.kind === 'offline'
  const securityBusy = security.kind === 'requested' || security.kind === 'running'
  return (
    <section className={SECTION}>
      <h3 className="text-[15px] font-medium text-ink">Server security updates</h3>
      <p className="mt-1 text-2xs text-ink-muted">
        Ubuntu's signed security fixes (nginx, OpenSSL, the kernel). They install automatically every day;
        this shows whether that is actually happening.
      </p>
      {problems.length > 0 && (
        <ul className="mt-3 flex flex-col gap-1 rounded-lg border border-line bg-paper p-3 text-[13px] text-ink">
          {problems.map(p => <li key={p.code}>⚠ {p.text}</li>)}
        </ul>
      )}
      <dl className="mt-3 grid grid-cols-[11rem_1fr] gap-y-1.5 text-[13px]">
        <dt className="text-ink-muted">Pending security fixes</dt>
        <dd className={clsx('text-ink', pending > 0 && 'font-medium')}>
          {osp.security_pending == null ? 'unknown' : pending}
          {pending > 0 && osp.security_packages?.length
            ? <span className="text-ink-muted"> ({osp.security_packages.join(', ')})</span> : null}
        </dd>
        <dt className="text-ink-muted">Automatic updates</dt>
        <dd className="text-ink">{au?.on ? 'on' : 'OFF'}</dd>
        <dt className="text-ink-muted">Last automatic run</dt>
        <dd className="text-ink">{fmtWhen(osp.last_run?.at)}{osp.last_run?.result ? ` (${osp.last_run.result})` : ''}</dd>
        <dt className="text-ink-muted">Reboot needed</dt>
        <dd className="text-ink">
          {osp.reboot_required
            ? <>yes, since {fmtWhen(osp.reboot_required_since)}
                {osp.reboot_packages?.length ? <span className="text-ink-muted"> ({osp.reboot_packages.join(', ')})</span> : null}</>
            : 'no'}
        </dd>
        <dt className="text-ink-muted">Checked</dt>
        <dd className="text-ink">{fmtWhen(osp.checked_at)}</dd>
        {upText && <>
          <dt className="text-ink-muted">Server</dt>
          <dd className="min-w-0 break-words text-ink">{upText}</dd>
        </>}
        {lastRestart.kind !== 'none' && <>
          <dt className="text-ink-muted">Last restart</dt>
          <dd className={clsx('min-w-0 break-words', lastRestart.tone === 'bad' ? 'text-red-deep' : 'text-ink')}>
            {lastRestart.text}
            {'detail' in lastRestart && lastRestart.detail
              ? <span className="block text-ink-muted">{lastRestart.detail}</span> : null}
          </dd>
        </>}
      </dl>
      {osp.can_apply ? (
        <div className="mt-4 flex flex-wrap items-center gap-2">
          <AccentButton accent="blue" className="px-3 text-[13px]"
            disabled={busy || !canEdit || pending === 0 || securityBusy || la?.state === 'requested' || la?.state === 'running'}
            onClick={onApply}>
            {pending === 0 ? 'No security updates to apply' : 'Apply security updates now'}
          </AccentButton>
          {osp.can_reboot && (
            <AccentButton accent={osp.reboot_required ? 'blue' : undefined} className="px-3 text-[13px]"
              disabled={busy || !canEdit || restartBusy || (lr?.state === 'rebooting' && lastRestart.kind === 'going_offline')}
              onClick={() => {
                if (window.confirm('Restart the server now? Neo is offline for about a minute; '
                  + 'conversations in progress pick up again after it comes back.')) onReboot()
              }}>
              Restart server
            </AccentButton>
          )}
          {!canEdit && <span className="text-2xs text-ink-muted">Super admins can apply and restart.</span>}
        </div>
      ) : (
        <div className="mt-4 rounded-lg border border-line bg-paper p-3 text-[13px] text-ink">
          <p className="font-medium">This server is patched by hand.</p>
          <p className="mt-1 text-ink-muted">
            It has no root updater, so these buttons can't run here. Install the security lane once, from the
            Neo repo on the server, to turn them on: <code>{osp.manual_commands?.install_lane ?? 'sudo bash tools/os_lane_install.sh'}</code>
          </p>
          <p className="mt-2 text-ink-muted">Or run by hand:</p>
          <ol className="mt-1 list-decimal pl-5 text-ink-muted">
            <li>Apply fixes: <code>{osp.manual_commands?.apply ?? 'sudo apt-get update && sudo unattended-upgrade -v'}</code></li>
            <li>Restart{osp.reboot_required ? ' (needed now)' : ''}: <code>{osp.manual_commands?.reboot ?? 'sudo reboot'}</code></li>
          </ol>
        </div>
      )}
      {restartLive && restartLive.kind !== 'none' && (
        <StatusLine tone={restartLive.tone} text={restartLive.text}
          detail={'detail' in restartLive ? restartLive.detail : null} />
      )}
      {security.kind !== 'none' && (
        <StatusLine tone={security.tone} text={security.text}
          detail={'detail' in security ? security.detail : null} />
      )}
      {osp.can_apply && <OsScheduleBlock sched={osp.schedule} canEdit={canEdit} onSaved={onReload} />}
    </section>
  )
}

/** The opening message of a "Fix with Neo" thread: the refusal verbatim plus
 *  what done looks like. The first step is to check whether the deploy
 *  branch already fixed it, because a refusal stays on this page until the
 *  next cut, long after a fix shipped. */
export function releaseFixPrompt(job: NeoReleaseJob, betaVersion: string | null): string {
  const what = job.action === 'publish-stable' ? 'publish' : 'release build'
  const lines = [
    `The Neo ${what} ${job.id} did not go through (state: ${job.state}). Please fix it.`,
    '',
    `Reason: ${job.summary || job.error || 'no reason was recorded'}`,
  ]
  if (job.sha) lines.push(`Commit it ran on: ${job.sha}`)
  if (job.blocked_files?.length) {
    lines.push('', 'Blocked files:')
    for (const f of job.blocked_files) lines.push(`- ${f.file} (${f.hits} hit${f.hits === 1 ? '' : 's'})`)
  }
  if (betaVersion) lines.push('', `Current beta: ${betaVersion}`)
  lines.push(
    '',
    'First check whether the current deploy branch already fixes this (run the leak gate on HEAD, ' +
      'or whatever check failed). If it does, tell me it is safe to cut a new beta and stop. ' +
      'If not, fix it on a fresh selfmod branch (move org data out of shipped code into an app, ' +
      'skill or setting rather than allowlisting it), run the tests, push, and give me the ' +
      'Approve & ship card. Then tell me to cut a new beta.',
  )
  return lines.join('\n')
}
