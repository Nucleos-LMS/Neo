import { useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import {
  ArrowLeft, CaretDown, CaretRight, CheckCircle, FileText, Warning, XCircle,
} from '@phosphor-icons/react'
import { ApiError, getTaskWorkerDetail } from '../../lib/api'
import type { TaskWorkerDetail, TaskWorkerItem } from '../../lib/api'
import { usd } from '../../pages/bots/format'
import { Markdown } from '../Markdown'
import { livenessLine } from '../live/ProgressCard'
import type { Liveness } from '../live/ProgressCard'
import { KIND_LABEL, workerStatusMeta } from './model'
import { WorkerStop } from './WorkerStop'
import { HeartbeatStrip, heartbeatSummary } from './WorkerActivity'
import { AttachmentImage } from '../AttachmentImage'

/**
 * ONE WORKER'S DRILL-IN (Avery: "should you be able to
 * click into a workers detail page? What would be there?").
 *
 * It replaces the list INSIDE the Workers dock / phone sheet, with a Back
 * control; it is not a page. Every string comes from
 * GET /api/tasks/<n>/workers/<id>, which redacts secrets and server paths
 * exactly like the tile does. It re-fetches whenever the panel's own poll
 * ticks (``tick``) while the worker is live, so there is one poll, not two.
 */

const KIND_LONG: Record<string, string> = { turn: 'Turn', job: 'Job', pane: 'Browser run' }

const BAR: Record<string, string> = {
  done: 'bg-green', failed: 'bg-red', stalled: 'bg-amber', paused: 'bg-ink-muted',
  queued: 'bg-ink-muted/50', running: 'bg-blue',
}
const TONE: Record<string, string> = {
  green: 'text-green', amber: 'text-amber', red: 'text-red', muted: 'text-ink-muted',
}

export function fmtDuration(secs: number | null | undefined): string | null {
  if (secs == null || secs < 0) return null
  if (secs < 60) return `${Math.round(secs)}s`
  const m = Math.floor(secs / 60)
  if (m < 60) return `${m}m ${Math.round(secs % 60)}s`
  const h = Math.floor(m / 60)
  return `${h}h ${m % 60}m`
}

function fmtTime(ts: number | null | undefined): string | null {
  if (!ts) return null
  return new Date(ts * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
}

const SHIP_LABEL: Record<string, { text: string; tone: string }> = {
  passed: { text: 'Check passed', tone: 'bg-green text-on-green' },
  shipped: { text: 'Shipped', tone: 'bg-green text-on-green' },
  already_shipped: { text: 'Already shipped', tone: 'bg-bubble text-ink-soft' },
  refused: { text: 'Refused', tone: 'bg-red text-on-red' },
  failed: { text: 'Failed', tone: 'bg-red text-on-red' },
  running: { text: 'Running', tone: 'bg-blue text-on-blue' },
}

function Section({ title, children, testid }: { title: string; children: React.ReactNode; testid?: string }) {
  return (
    <section className="mt-3" data-testid={testid}>
      <h3 className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-ink-soft">{title}</h3>
      {children}
    </section>
  )
}

function Lines({ name, lines, truncated, testid }: { name: string; lines: string[]; truncated: boolean; testid: string }) {
  const [open, setOpen] = useState(false)
  return (
    <div className="rounded-card border border-line" data-testid={testid}>
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen(o => !o)}
        className="flex w-full items-center gap-1.5 px-2 py-1.5 text-left text-[12px] text-ink hover:bg-bubble/60"
      >
        {open ? <CaretDown size={12} /> : <CaretRight size={12} />}
        <FileText size={12} className="text-ink-muted" />
        <span className="truncate font-medium">{name}</span>
        <span className="ml-auto shrink-0 text-[11px] text-ink-muted">
          {truncated ? `first ${lines.length} lines` : `${lines.length} lines`}
        </span>
      </button>
      {open && (
        <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words border-t border-line px-2 py-1.5 font-mono text-[11px] leading-snug text-ink-soft">
          {lines.join('\n')}
        </pre>
      )}
    </div>
  )
}

export function WorkerDetail({
  taskNumber, workerId, fallback, tick, onBack, onChanged,
}: {
  taskNumber: number
  workerId: string
  /** The tile's own item, shown at once while the detail loads. */
  fallback: TaskWorkerItem | null
  /** Changes on every panel poll; a live worker re-fetches on it. */
  tick: number | undefined
  onBack: () => void
  onChanged?: () => void
}) {
  const [d, setD] = useState<TaskWorkerDetail | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [gone, setGone] = useState(false)
  const liveRef = useRef(true)
  const backRef = useRef<HTMLButtonElement>(null)
  const logRef = useRef<HTMLPreElement>(null)
  const streamRef = useRef<HTMLOListElement>(null)
  // Auto-follow the stream unless the reader scrolled up to read.
  const followRef = useRef(true)

  useEffect(() => { backRef.current?.focus() }, [workerId])

  useEffect(() => {
    if (d && !liveRef.current) return // finished: one fetch is the whole story
    let alive = true
    getTaskWorkerDetail(taskNumber, workerId).then(v => {
      if (!alive) return
      setD(v)
      setErr(null)
      liveRef.current = workerStatusMeta(v.item.status).live
    }).catch(e => {
      if (!alive) return
      if (e instanceof ApiError && e.status === 404) { setGone(true); return }
      setErr(e instanceof Error ? e.message : 'Could not load')
    })
    return () => { alive = false }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskNumber, workerId, tick])

  // Keep the log pinned to its newest line while it grows.
  useEffect(() => {
    const el = logRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [d?.log?.length, d?.log?.[d.log.length - 1]])

  const lastStream = d?.stream?.length ? d.stream[d.stream.length - 1] : null
  useEffect(() => {
    const el = streamRef.current
    if (el && followRef.current) el.scrollTop = el.scrollHeight
  }, [d?.stream?.length, lastStream?.t, lastStream?.text])

  const w = d?.item ?? fallback
  const meta = workerStatusMeta(w?.status ?? 'unknown')
  const live = livenessLine((d?.liveness ?? null) as Liveness | null, !!d?.progress?.done)
  const started = fmtTime(w?.started_at)
  const finished = fmtTime(w?.finished_at)
  const dur = fmtDuration(d?.duration_secs)
  const ship = d?.ship
  const shipLabel = ship?.outcome ? SHIP_LABEL[ship.outcome] : null

  return (
    <div data-testid="worker-detail" data-worker-id={workerId}>
      <button
        ref={backRef}
        type="button"
        onClick={onBack}
        data-testid="worker-detail-back"
        className="-ml-1 mb-2 inline-flex items-center gap-1 rounded-pill px-1.5 py-1 text-[12px] font-medium text-ink-soft hover:bg-bubble hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
      >
        <ArrowLeft size={12} /> All workers
      </button>

      {gone && (
        <p className="rounded-card border border-line p-3 text-[13px] text-ink-soft" data-testid="worker-detail-gone">
          This worker is no longer listed for this task.
        </p>
      )}

      {w && !gone && (
        <>
          {/* (a) header */}
          <div className={clsx('relative overflow-hidden rounded-card border p-2.5', meta.border)} data-testid="worker-detail-header">
            <span className="relative flex items-center gap-1.5">
              <span aria-hidden className={clsx('inline-flex size-2 rounded-full', meta.dot)} />
              <span className="text-[11px] font-semibold uppercase tracking-wide text-ink-soft" data-testid="detail-status">{meta.label}</span>
              <span className="ml-auto rounded-pill bg-bubble px-1.5 text-[10px] font-medium leading-4 text-ink-soft">
                {KIND_LONG[w.kind] ?? KIND_LABEL[w.kind] ?? w.kind}
              </span>
            </span>
            <h3 className="relative mt-1 break-words text-[15px] font-semibold leading-snug text-ink">{w.name}</h3>
            <dl className="relative mt-1.5 grid grid-cols-[auto,1fr] gap-x-3 gap-y-0.5 text-[12px] tnum">
              {started && (<><dt className="text-ink-muted">Started</dt><dd className="text-ink-soft">{started}</dd></>)}
              {finished && (<><dt className="text-ink-muted">Finished</dt><dd className="text-ink-soft">{finished}</dd></>)}
              {dur && (<><dt className="text-ink-muted">{meta.live ? 'Running for' : 'Took'}</dt><dd className="text-ink-soft">{dur}</dd></>)}
              {(d?.model ?? w.model) && (() => {
                const m = (d?.model ?? w.model)!
                return (
                  <>
                    <dt className="text-ink-muted">{m.ids.length > 1 ? 'Models' : 'Model'}</dt>
                    <dd className="text-ink-soft" data-testid="detail-model">
                      {m.ids.map((id, i) => (
                        <span key={id} title={id} className="mr-1 inline-flex items-center rounded-pill bg-bubble px-1.5 text-[11px] font-medium leading-5 text-ink-soft">
                          {m.requested ? `Requested: ${m.labels[i] ?? id}` : (m.labels[i] ?? id)}
                        </span>
                      ))}
                      {m.requested && (
                        <span className="block text-[11px] leading-snug text-ink-muted">Asked for with --model; no transcript has confirmed it yet.</span>
                      )}
                    </dd>
                  </>
                )
              })()}
              {heartbeatSummary(w.heartbeat) && (
                <><dt className="text-ink-muted">Activity</dt><dd className="text-ink-soft" data-testid="detail-activity">{heartbeatSummary(w.heartbeat)}</dd></>
              )}
              {d?.exit != null && (
                <><dt className="text-ink-muted">Exit code</dt><dd className={clsx(d.exit === 0 ? 'text-ink-soft' : 'font-semibold text-red')} data-testid="detail-exit">{String(d.exit)}</dd></>
              )}
              {w.cost_usd != null && (
                <>
                  <dt className="text-ink-muted">Cost</dt>
                  <dd className="text-ink-soft" data-testid="detail-cost">
                    {w.cost_lower_bound ? '≥ ' : ''}{usd(w.cost_usd)}
                    {w.cost_note && <span className="block text-[11px] leading-snug text-ink-muted">{w.cost_note}</span>}
                  </dd>
                </>
              )}
            </dl>
            <HeartbeatStrip
              hb={w.heartbeat}
              tone={w.status === 'possibly_hung' ? 'text-amber' : meta.live ? 'text-blue' : 'text-ink-muted'}
            />
            {meta.live && (
              <div className="relative mt-2 flex">
                <WorkerStop w={w} taskNumber={taskNumber} onChanged={onChanged} />
              </div>
            )}
          </div>

          {err && <p className="mt-2 text-2xs text-amber-deep">Live view paused: {err}</p>}
          {!d && !err && <div className="mt-3 h-24 animate-pulse rounded-card bg-bubble" aria-hidden />}

          {/* (g) ship / promotion verdict */}
          {ship && (
            <Section title={ship.kind === 'promote' ? 'Promotion' : ship.kind === 'check' ? 'Promotion check' : 'Ship'} testid="detail-ship">
              <div className="rounded-card border border-line p-2.5 text-[12px]">
                {shipLabel && (
                  <span className={clsx('inline-flex rounded-pill px-2 py-0.5 text-[11px] font-semibold', shipLabel.tone)} data-testid="detail-ship-outcome">
                    {ship.outcome === 'shipped' || ship.outcome === 'already_shipped'
                      ? `${shipLabel.text}${ship.sha ? ` ${ship.sha.slice(0, 7)}` : ''}`
                      : shipLabel.text}
                  </span>
                )}
                {ship.reason && <p className="mt-1.5 break-words text-ink-soft" data-testid="detail-ship-reason">{ship.reason}</p>}
                <dl className="mt-1.5 grid grid-cols-[auto,1fr] gap-x-3 gap-y-0.5">
                  {ship.branch && (<><dt className="text-ink-muted">Branch</dt><dd className="break-all font-mono text-[11px] text-ink-soft">{ship.branch}</dd></>)}
                  {ship.sha && (<><dt className="text-ink-muted">Commit</dt><dd className="font-mono text-[11px] text-ink-soft">{ship.sha.slice(0, 12)}</dd></>)}
                </dl>
                {ship.card && (
                  <p className="mt-1.5 text-ink-muted" data-testid="detail-ship-card">
                    Its approval card was posted in{' '}
                    {ship.card.task && ship.card.task !== taskNumber
                      ? <a className="text-blue underline" href={`/app/tasks/${ship.card.task}`}>task {ship.card.task}</a>
                      : 'this thread'}.
                  </p>
                )}
              </div>
            </Section>
          )}

          {/* (h) pane pilot */}
          {d?.pane && (
            <Section title="Browser run" testid="detail-pane">
              <dl className="grid grid-cols-[auto,1fr] gap-x-3 gap-y-0.5 text-[12px]">
                {d.pane.goal && (<><dt className="text-ink-muted">Goal</dt><dd className="text-ink-soft">{d.pane.goal}</dd></>)}
                {d.pane.device && (<><dt className="text-ink-muted">Device</dt><dd className="text-ink-soft">{d.pane.device}</dd></>)}
                {d.pane.site && (<><dt className="text-ink-muted">Site</dt><dd className="text-ink-soft">{d.pane.site}</dd></>)}
                {d.pane.summary && (<><dt className="text-ink-muted">Latest</dt><dd className="text-ink-soft">{d.pane.summary}</dd></>)}
              </dl>
            </Section>
          )}

          {/* (b) what it was asked to do */}
          {d && (d.command || d.script || d.brief) && (
            <Section title="What it was asked to do" testid="detail-asked">
              {d.command && (
                <pre className="whitespace-pre-wrap break-words rounded-card bg-bubble px-2 py-1.5 font-mono text-[11px] leading-snug text-ink" data-testid="detail-command">
                  {d.command}
                </pre>
              )}
              <div className="mt-1.5 grid gap-1.5">
                {d.script && <Lines name={d.script.name} lines={d.script.lines} truncated={d.script.truncated} testid="detail-script" />}
                {d.brief && <Lines name={d.brief.name} lines={d.brief.lines} truncated={d.brief.truncated} testid="detail-brief" />}
              </div>
            </Section>
          )}

          {/* (c) progress */}
          {d && (d.progress || live) && (
            <Section title="Progress" testid="detail-progress">
              {live && <p className={clsx('mb-1 text-[12px]', TONE[live.tone])} data-testid="detail-liveness">{live.text}</p>}
              {d.progress?.headline && <p className="mb-1 text-[13px] text-ink">{d.progress.headline}</p>}
              <div className="flex flex-col gap-1">
                {(d.progress?.stages ?? []).map((s, i) => {
                  const state = (s.state ?? 'running').toLowerCase()
                  const done = Number(s.done) || 0
                  const total = Number(s.total) || 0
                  const pct = total > 0 ? Math.min(100, (done / total) * 100) : state === 'done' ? 100 : 0
                  return (
                    <div key={i} className="rounded-lg px-1 py-1" data-testid="detail-stage">
                      <span className="flex items-center gap-2">
                        <span className="min-w-0 flex-1 truncate text-[12.5px] text-ink">{s.label}</span>
                        <span className="shrink-0 text-2xs tabular-nums text-ink-soft">{total > 0 ? `${done}/${total}` : state}</span>
                        {state === 'failed' && <XCircle size={13} weight="fill" className="shrink-0 text-red" />}
                        {state === 'done' && <CheckCircle size={13} weight="fill" className="shrink-0 text-green" />}
                        {state === 'stalled' && <Warning size={13} weight="fill" className="shrink-0 text-amber" />}
                      </span>
                      <span className="mt-1 block h-1 w-full overflow-hidden rounded-pill bg-bubble">
                        <span className={clsx('block h-full rounded-pill', BAR[state] ?? 'bg-blue')} style={{ width: `${pct}%` }} />
                      </span>
                      {s.note && <span className="mt-0.5 block text-2xs text-ink-muted">{s.note}</span>}
                    </div>
                  )
                })}
              </div>
            </Section>
          )}

          {/* (e) result */}
          {d?.result && (
            <Section title={`Result · ${d.result.name}`} testid="detail-result">
              <div className="max-h-80 overflow-auto rounded-card border border-line px-2.5 py-1 text-[13px]">
                <Markdown text={d.result.markdown} />
              </div>
            </Section>
          )}

          {/* (f) files */}
          {d && d.files.length > 0 && (
            <Section title="Files it named" testid="detail-files">
              <ul className="grid grid-cols-2 gap-1.5">
                {d.files.map(f => (
                  <li key={f.name} className="min-w-0">
                    <a href={f.url} target="_blank" rel="noreferrer" className="block rounded-card border border-line p-1 hover:border-blue" title={f.name}>
                      {f.image
                        ? <AttachmentImage src={f.url} alt={f.name} loading="lazy" compact fallbackClassName="aspect-[16/10] w-full !rounded" className="aspect-[16/10] w-full rounded object-cover" />
                        : <span className="flex aspect-[16/10] w-full items-center justify-center rounded bg-bubble"><FileText size={20} className="text-ink-muted" /></span>}
                      <span className="mt-0.5 block truncate text-[11px] text-ink-soft">{f.name}</span>
                    </a>
                  </li>
                ))}
              </ul>
            </Section>
          )}

          {/* (g) live stream: what it is saying */}
          {d && w.kind !== 'pane' && d.stream_kind !== 'log' && (d.stream_kind === 'transcript' || meta.live) && (
            <Section title={meta.live ? 'Live stream' : 'What it said'} testid="detail-stream">
              {d.stream && d.stream.length > 0 ? (
                <ol
                  ref={streamRef}
                  onScroll={e => {
                    const el = e.currentTarget
                    followRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24
                  }}
                  className="max-h-80 overflow-auto rounded-card bg-bubble px-2 py-1.5 text-[12px] leading-snug"
                  data-testid="detail-stream-lines"
                >
                  {d.stream.map((e, i) => (
                    <li key={i} className="border-b border-line/60 py-1 last:border-0" data-kind={e.kind}>
                      {e.kind === 'tool' ? (
                        <span className="block break-words font-mono text-[11px] text-ink-soft">
                          <span className="font-semibold text-ink">{e.text.split(':')[0]}</span>
                          {e.text.includes(':') ? e.text.slice(e.text.indexOf(':')) : ''}
                        </span>
                      ) : (
                        <span className="block break-words text-ink">{e.text}</span>
                      )}
                    </li>
                  ))}
                </ol>
              ) : (
                <p className="text-[12px] text-ink-muted" data-testid="detail-stream-empty">
                  {d.stream_kind === 'transcript' ? 'Nothing said yet.' : 'No live stream recorded for this job.'}
                </p>
              )}
            </Section>
          )}

          {/* (d) log */}
          {d && w.kind !== 'pane' && w.kind !== 'turn' && (
            <Section
              title={d.stream_kind === 'log' && meta.live ? 'Live stream (its log)' : meta.live ? 'Log (live)' : 'Log'}
              testid="detail-log"
            >
              {d.log.length > 0 ? (
                <pre
                  ref={logRef}
                  className="max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-card bg-bubble px-2 py-1.5 font-mono text-[11px] leading-snug text-ink-soft"
                  data-testid="detail-log-lines"
                >
                  {d.log.join('\n')}
                </pre>
              ) : (
                <p className="text-[12px] text-ink-muted" data-testid="detail-log-empty">
                  {d.log_empty_hint
                    ? 'Empty until it ends: a claude -p job writes its whole reply when it finishes.'
                    : 'Nothing logged yet.'}
                </p>
              )}
            </Section>
          )}
        </>
      )}
    </div>
  )
}
