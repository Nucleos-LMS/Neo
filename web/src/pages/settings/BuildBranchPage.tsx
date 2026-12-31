import { Fragment, useCallback, useEffect, useRef, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import clsx from 'clsx'
import {
  ArrowClockwise, ArrowSquareOut, CheckCircle, GitBranch, Warning,
} from '@phosphor-icons/react'
import {
  getSelfmodBranch, promoteSelfmod, resolveSelfmod, retireSelfmod, stopSelfmod,
  type SelfmodBranchDetail, type SelfmodGithubStatus,
} from '../../lib/api'
import { outcomeLabel, outcomeTone, rowIsInert } from '../../lib/selfmod'
import { PromotionSteps } from '../../components/PromotionSteps'

/**
 * The promotion page: everything the engine knows about ONE selfmod branch
 * (/settings/build/<branch>).
 *
 * Until now this story lived in four places: the approval card truncates the
 * refusal reason, the GitHub run link was buried in the journal (SSH), the
 * files a branch touches were only in `git diff`, and prior attempts only in
 * the history list's one-line rows. One endpoint (`/api/selfmod/branch/<b>`)
 * carries it all; this page just lays it out in reading order — what it is,
 * what you can do to it, what the engine did, why the gate said no, what it
 * changes, and what happened every time before.
 *
 * Same two ground rules as NeoUpdates: approving RESTARTS the server this
 * page talks to (a failed poll mid-run means "restarting", never "broken"),
 * and it is super-admin only — a 403 renders a quiet note, not an error.
 */

const POLL_MS = 5000

const STOP_STAGE_TEXT: Record<string, string> = {
  aborted: 'Stopped — the engine aborted before changing anything.',
  cancelling_tests: 'Stopped — cancelling the GitHub runs; nothing shipped.',
  finishing_step: 'Stopping — a deploy/restart step is mid-flight, so it finishes that step and then stops.',
}

function _status(e: unknown): number | undefined {
  return (e as { status?: number } | null)?.status ?? undefined
}

function when(ts: number | null | undefined): string {
  if (!ts) return ''
  return new Date(ts * 1000).toLocaleString(undefined,
    { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
}

/** The one-letter git status as a word — the letters are for the tooltip. */
function fileStatusLabel(s: string): string {
  if (s.startsWith('A')) return 'added'
  if (s.startsWith('D')) return 'deleted'
  if (s.startsWith('R')) return 'renamed'
  if (s.startsWith('C')) return 'copied'
  return 'changed'
}

function ghTone(state: string | null): string {
  if (state === 'success') return 'text-sage-deep'
  if (state === 'failure' || state === 'error') return 'text-red'
  return 'text-ink-muted'
}

export function BuildBranchPage() {
  // The branch name itself contains slashes (selfmod/…), so the route is
  // `build/*` and the splat IS the branch.
  const branch = useParams()['*'] ?? ''
  const [data, setData] = useState<SelfmodBranchDetail | null>(null)
  const [denied, setDenied] = useState<'forbidden' | 'missing' | null>(null)
  const [action, setAction] = useState<
    | { k: 'idle' }
    | { k: 'working'; what: string }
    | { k: 'stopped'; stage: string; note?: string }
    | { k: 'error'; message: string }
  >({ k: 'idle' })
  const alive = useRef(true)
  const timer = useRef<number | undefined>(undefined)

  const load = useCallback(async () => {
    try {
      const d = await getSelfmodBranch(branch)
      if (!alive.current) return
      setData(d)
      setDenied(null)
    } catch (e) {
      const s = _status(e)
      if (s === 401 || s === 403) setDenied('forbidden')
      else if (s === 404) setDenied('missing')
      // anything else: a restart blip — keep what we have, the poll retries
    }
  }, [branch])

  // One poll for the whole page: every 5 s while the engine runs (or while a
  // tap of ours is settling), otherwise just the initial load.
  const running = Boolean(data?.running)
  const working = action.k === 'working'
  useEffect(() => {
    alive.current = true
    void load()
    return () => { alive.current = false; if (timer.current) window.clearTimeout(timer.current) }
  }, [load])
  useEffect(() => {
    if (!running && !working) return
    const tick = () => {
      void load().finally(() => {
        if (alive.current) timer.current = window.setTimeout(tick, POLL_MS)
      })
    }
    timer.current = window.setTimeout(tick, POLL_MS)
    return () => { if (timer.current) window.clearTimeout(timer.current) }
  }, [running, working, load])

  const ship = async () => {
    const p = data?.pending
    if (!p) return
    setAction({ k: 'working', what: 'shipping' })
    try {
      const r = await promoteSelfmod(branch, p.sha)
      if (r?.error) setAction({ k: 'error', message: r.detail || r.error })
      else void load()
      // The steps list below IS the progress view from here on.
    } catch (e) {
      const s = _status(e)
      if (s === 0 || s === 502 || s === 503 || s === 504) return // restarting = working
      setAction({ k: 'error', message: (e as Error)?.message || 'Could not start' })
    } finally {
      setAction(cur => (cur.k === 'working' ? { k: 'idle' } : cur))
    }
  }

  const stop = async () => {
    setAction({ k: 'working', what: 'stopping' })
    try {
      const r = await stopSelfmod(branch)
      if (r?.error) setAction({ k: 'error', message: r.detail || r.error })
      else setAction({ k: 'stopped', stage: r?.stage ?? 'aborted', note: r?.note })
      void load()
    } catch (e) {
      setAction({ k: 'error', message: (e as Error)?.message || 'Could not stop it' })
    }
  }

  // Two taps on purpose, same as the console: the first arms, the second
  // deletes the branch on origin.
  const [retireArmed, setRetireArmed] = useState(false)
  const retire = async () => {
    if (!retireArmed) { setRetireArmed(true); return }
    setRetireArmed(false)
    setAction({ k: 'working', what: 'retiring' })
    try {
      const r = await retireSelfmod(branch, 'retired from the promotion page')
      if (r?.error) setAction({ k: 'error', message: r.detail || r.error })
      else setAction({ k: 'idle' })
      void load()
    } catch (e) {
      setAction({ k: 'error', message: (e as Error)?.message || 'Could not retire' })
    }
  }

  const [asked, setAsked] = useState<number | null>(null)
  const askNeo = async () => {
    setAction({ k: 'working', what: 'asking' })
    const reason = lastRefusal(data) || 'the promotion gate refused this branch'
    try {
      const r = await resolveSelfmod(branch, reason)
      if (r?.task_number || r?.already_asked) {
        setAsked(r.task_number ?? null)
        setAction({ k: 'idle' })
      } else {
        setAction({ k: 'error', message: r?.detail || r?.error || 'Could not hand this to Neo' })
      }
    } catch (e) {
      setAction({ k: 'error', message: (e as Error)?.message || 'Could not hand this to Neo' })
    }
  }

  if (denied === 'forbidden') {
    return <p className="max-w-[46rem] text-[13px] text-ink-muted">
      This page shows Neo&rsquo;s own promotions and is super-admin only.
    </p>
  }
  if (denied === 'missing') {
    return <div className="max-w-[46rem]">
      <p className="text-[13px] text-ink-muted">
        No record of <code className="text-[12px]">{branch}</code> — not on origin,
        no ledger entries, no prior attempts.
      </p>
      <Link to="/settings/build" className="mt-2 inline-block text-[13px] underline">Back to Build</Link>
    </div>
  }
  if (!data) {
    return <p className="max-w-[46rem] text-[13px] text-ink-muted">Loading…</p>
  }

  const p = data.pending
  const unauthorized = p ? p.commits.filter(c => !c.authorized_by).length : 0
  const redLegs = (data.github?.statuses ?? []).filter(
    s => s.state === 'failure' || s.state === 'error')
  const failedTests = lastGateFailures(data)

  return (
    <div className="flex max-w-[46rem] flex-col gap-5">
      {/* 1. What this is: the card's title, never the head commit subject. */}
      <header>
        <h2 className="text-[17px] font-medium text-ink">{data.title}</h2>
        <p className="mt-1 flex flex-wrap items-baseline gap-x-2 text-[13px] text-ink-muted">
          <GitBranch size={13} weight="bold" className="relative top-[2px] inline" />
          <code className="text-[12px] text-ink-soft">{data.branch}</code>
          {p && <span>{p.commits.length} commit{p.commits.length === 1 ? '' : 's'} · {p.sha.slice(0, 7)}</span>}
          {p && p.authorized_by_emails.length > 0 &&
            <span>asked by {p.authorized_by_emails.join(', ')}</span>}
        </p>
        <p className="mt-1 flex flex-wrap gap-x-3 text-[13px]">
          {data.origin_task != null && (
            <Link to={`/tasks/${data.origin_task}`} className="underline underline-offset-2">
              Asked in #{data.origin_task}
            </Link>
          )}
          {data.task_number != null && data.task_number !== data.origin_task && (
            <Link to={`/tasks/${data.task_number}`} className="underline underline-offset-2">
              Build thread #{data.task_number}
            </Link>
          )}
        </p>
      </header>

      {/* 2. The buttons. Stop exists only while an engine is live. */}
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          disabled={!p || running || working || unauthorized > 0}
          onClick={() => void ship()}
          className="rounded-pill bg-echo-deep px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-on-echo-deep disabled:opacity-50"
        >
          {running ? 'Shipping…' : 'Approve & ship'}
        </button>
        <button
          type="button"
          disabled={working}
          onClick={() => void retire()}
          className={clsx(
            'rounded-pill border px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide disabled:opacity-50',
            retireArmed ? 'border-red bg-red/10 text-red' : 'border-line text-ink-muted',
          )}
        >
          {retireArmed ? 'Confirm retire' : 'Retire'}
        </button>
        {asked ? (
          <span className="text-[13px] text-ink-soft">
            Handed to Neo in <Link to={`/tasks/${asked}`} className="underline">#{asked}</Link>.
          </span>
        ) : (
          <button
            type="button"
            disabled={working}
            onClick={() => void askNeo()}
            className="rounded-pill border border-line px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-ink disabled:opacity-50"
          >
            Ask Neo to resolve
          </button>
        )}
        {running && (
          <button
            type="button"
            disabled={working}
            onClick={() => void stop()}
            className="ml-auto rounded-pill border border-red px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-red disabled:opacity-50"
          >
            Stop
          </button>
        )}
      </div>
      {unauthorized > 0 && (
        <p className="text-2xs text-red">
          {unauthorized} commit{unauthorized === 1 ? ' does' : 's do'} not record who asked
          for the change — shipping will be refused.
        </p>
      )}
      {action.k === 'stopped' && (
        <p className="flex items-start gap-1.5 text-[13px] text-ink-soft">
          <Warning size={14} weight="bold" className="mt-0.5 shrink-0 text-amber-deep" />
          {STOP_STAGE_TEXT[action.stage] ?? `Stopped (${action.stage}).`}
          {action.note ? ` ${action.note}` : ''}
        </p>
      )}
      {action.k === 'error' && (
        <p className="flex items-start gap-1.5 text-[13px] text-red">
          <Warning size={14} weight="bold" className="mt-0.5 shrink-0" />
          <span className="whitespace-pre-wrap">{action.message}</span>
        </p>
      )}

      {/* 3. What the engine did, step by step — live while it runs. */}
      <section>
        <h3 className="mb-2 text-2xs font-semibold uppercase tracking-wide text-ink-muted">
          Steps
        </h3>
        <PromotionSteps events={data.events} running={running} />
      </section>

      {/* 4. The gate's verdict: each leg, and for a red one the failing tests
            and the run itself, one tap away. */}
      {data.github && data.github.statuses.length > 0 && (
        <section>
          <h3 className="mb-2 text-2xs font-semibold uppercase tracking-wide text-ink-muted">
            Gate result <span className="normal-case">({data.github.sha.slice(0, 7)})</span>
          </h3>
          <ul className="flex flex-col gap-1.5">
            {[...redLegs, ...(data.github.statuses.filter(s => !redLegs.includes(s)))]
              .map((s: SelfmodGithubStatus, i) => (
                <li key={`${s.context}-${i}`} className="flex flex-wrap items-baseline gap-x-2 text-[12.5px]">
                  {s.state === 'success'
                    ? <CheckCircle size={13} weight="bold" className="relative top-[2px] shrink-0 text-sage-deep" />
                    : s.state === 'failure' || s.state === 'error'
                      ? <Warning size={13} weight="bold" className="relative top-[2px] shrink-0 text-red" />
                      : <ArrowClockwise size={13} weight="bold" className="relative top-[2px] shrink-0 text-ink-muted" />}
                  <code className="text-[12px] text-ink">{s.context}</code>
                  <span className={clsx('font-medium', ghTone(s.state))}>{s.state ?? 'pending'}</span>
                  {s.description && <span className="text-ink-muted">{s.description}</span>}
                  {s.target_url && (
                    <a href={s.target_url} target="_blank" rel="noreferrer"
                       className="inline-flex items-center gap-1 underline underline-offset-2">
                      View the run <ArrowSquareOut size={11} weight="bold" />
                    </a>
                  )}
                </li>
              ))}
          </ul>
          {failedTests.length > 0 && (
            <div className="mt-2 rounded-card border border-red/40 bg-red/5 px-3 py-2">
              <p className="text-2xs font-semibold uppercase tracking-wide text-red">Failing tests</p>
              <ul className="mt-1 flex flex-col gap-0.5">
                {failedTests.map(t => (
                  <li key={t}><code className="text-[12px] text-ink-soft">{t}</code></li>
                ))}
              </ul>
            </div>
          )}
        </section>
      )}

      {/* 5. The files it changes. */}
      {p && p.files.length > 0 && (
        <section>
          <h3 className="mb-2 text-2xs font-semibold uppercase tracking-wide text-ink-muted">
            Files changed <span className="normal-case">({p.files.length})</span>
          </h3>
          <ul className="flex flex-col gap-1">
            {p.files.map(f => (
              <li key={`${f.status}-${f.path}`} className="flex items-baseline gap-2 text-[12.5px]">
                <span title={f.status} className={clsx(
                  'w-14 shrink-0 text-2xs',
                  f.status.startsWith('D') ? 'text-red'
                    : f.status.startsWith('A') ? 'text-sage-deep' : 'text-ink-muted',
                )}>
                  {fileStatusLabel(f.status)}
                </span>
                <code className="min-w-0 break-all text-[12px] text-ink-soft">
                  {f.from ? <>{f.from} → </> : null}{f.path}
                </code>
              </li>
            ))}
          </ul>
        </section>
      )}

      {/* 6. Every attempt so far. The detail column is the FULL text — the
            truncated card is why this page exists. */}
      {data.attempts.length > 0 && (
        <section>
          <h3 className="mb-2 text-2xs font-semibold uppercase tracking-wide text-ink-muted">
            Attempts <span className="normal-case">({data.attempts.length})</span>
          </h3>
          <table className="w-full border-collapse text-[12.5px]">
            <thead>
              <tr className="border-b border-line text-left text-2xs uppercase tracking-wide text-ink-muted">
                <th className="py-1 pr-3 font-semibold">Outcome</th>
                <th className="py-1 pr-3 font-semibold">Commit</th>
                <th className="py-1 pr-3 font-semibold">Approver</th>
                <th className="py-1 font-semibold">When</th>
              </tr>
            </thead>
            <tbody>
              {data.attempts.map(a => (
                <Fragment key={a.id}>
                  <tr className={clsx('border-b border-line/50 align-baseline',
                                      rowIsInert(a.status) && 'opacity-60')}>
                    <td className={clsx('py-1.5 pr-3 font-medium', outcomeTone(a.status))}>
                      {outcomeLabel(a.status)}
                    </td>
                    <td className="py-1.5 pr-3"><code className="text-[11.5px]">{a.sha.slice(0, 7)}</code></td>
                    <td className="py-1.5 pr-3 text-ink-soft">{a.approver}</td>
                    <td className="py-1.5 text-ink-muted">
                      <time>{when(a.decided_at ?? a.created_at)}</time>
                    </td>
                  </tr>
                  {a.detail && (
                    <tr className={clsx(rowIsInert(a.status) && 'opacity-60')}>
                      <td colSpan={4} className="border-b border-line/50 pb-2 pt-0.5">
                        <p className="whitespace-pre-wrap text-2xs text-ink-muted">{a.detail}</p>
                      </td>
                    </tr>
                  )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </section>
      )}

      {/* 7. The commits. */}
      {p && p.commits.length > 0 && (
        <section>
          <h3 className="mb-2 text-2xs font-semibold uppercase tracking-wide text-ink-muted">
            Commits
          </h3>
          <ul className="flex flex-col gap-1">
            {p.commits.map(c => (
              <li key={c.sha} className="flex items-baseline gap-2 text-[12.5px] text-ink-soft">
                <code className="shrink-0 text-[11.5px] text-ink-muted">{c.sha.slice(0, 7)}</code>
                <span className="min-w-0">
                  {c.subject}
                  {!c.authorized_by && (
                    <span className="ml-1.5 rounded-pill border border-red/40 px-1.5 py-0.5 text-[10px] text-red">
                      no authorizer
                    </span>
                  )}
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  )
}

/** The newest gate-red event's failing test names — what section 4 lists. */
function lastGateFailures(d: SelfmodBranchDetail | null): string[] {
  if (!d) return []
  for (let i = d.events.length - 1; i >= 0; i--) {
    const e = d.events[i]
    if (e.event === 'github_gate_red' && Array.isArray(e.failed) && e.failed.length) {
      return e.failed as string[]
    }
  }
  return []
}

/** The newest refusal's full reason — the text "Ask Neo to resolve" hands over. */
function lastRefusal(d: SelfmodBranchDetail | null): string | null {
  if (!d) return null
  for (let i = d.events.length - 1; i >= 0; i--) {
    const e = d.events[i]
    if ((e.event === 'refused' || e.event === 'content_refusal') && e.reason) {
      return String(e.reason)
    }
  }
  const a = d.attempts.find(x => x.status === 'refused' && x.detail)
  return a?.detail ?? null
}
