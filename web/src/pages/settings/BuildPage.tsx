import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import clsx from 'clsx'
import { ArrowRight, GitBranch, NotePencil } from '@phosphor-icons/react'
import {
  listChangeRequests, listSelfmodPending,
  type ChangeRequest, type SelfmodBranch,
} from '../../lib/api'
import { NeoUpdates } from '../../components/NeoUpdates'
import { AutoShipPanel } from '../../components/AutoShipPanel'
import { ChangeRequestActions } from '../../components/ChangeRequests'
import { GateSettings } from './GateSettings'
import { usePaintState } from '../../lib/paintCache'

/** 401/403: the empty state is the honest render. Anything else (network,
 *  5xx, a timeout) is a load that did not happen. */
function isAuthFailure(e: unknown): boolean {
  const status = (e as { status?: number } | null)?.status
  return status === 401 || status === 403
}

/**
 * Build — self-improvement and build requests, in one list.
 *
 * "In self improvement and build requests section, include
 * both the prs section and the build requests, make it filterable by both.
 * Clicking one opens a dedicated thread for it. And can filter by request
 * type, status, etc, so can easily see just open or in progress ones, by
 * default it doesn't show completed ones."
 *
 * The two halves were separate panels that disagreed. A request said "being
 * built" while its branch sat pushed and green, waiting for a tap nobody knew
 * was owed:, 27 rows showed 11 "in progress", of which 4 had
 * already shipped, 1 was a branch he had retired, and 3 were waiting on him.
 * One list, keyed on the branch, is what makes that visible — a request and
 * the branch built from it are ONE piece of work and render as one row.
 */

type Kind = 'request' | 'branch'

type Item = {
  key: string
  kind: Kind
  title: string
  stage: string
  who: string | null
  at: number | null
  /** The thread this row opens into: where the work is, or where it was asked. */
  task: number | null
  /** The conversation it was asked in, when that is a different thread. */
  origin: number | null
  branch: string | null
  detail: string | null
  request: ChangeRequest | null
}

/** Terminal stages: real work, already finished. Hidden until asked for. */
const COMPLETED = new Set(['done', 'declined', 'withdrawn'])

/** Stages with a build thread still worth standing in. */
const WORKING = new Set(['building', 'awaiting_approval', 'done'])

const STAGE_LABEL: Record<string, string> = {
  filed: 'Needs review',
  building: 'In progress',
  awaiting_approval: 'Waiting on you',
  done: 'Shipped',
  declined: 'Closed',
  withdrawn: 'Withdrawn',
}

function stageTone(stage: string): string {
  if (stage === 'awaiting_approval') return 'bg-amber/15 text-amber-deep'
  if (stage === 'done') return 'bg-sage/15 text-sage-deep'
  if (stage === 'filed') return 'bg-echo/10 text-echo-deep'
  if (stage === 'building') return 'bg-ink/[0.07] text-ink-soft'
  return 'bg-ink/[0.05] text-ink-muted'
}

function when(ts: number | null): string {
  if (!ts) return ''
  return new Date(ts * 1000).toLocaleString(undefined,
    { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
}

export function BuildPage() {
  // Paint from the last state since login and refresh underneath (Avery:
  // a page that opens to "0 open" because a load failed is a
  // broken page, not an empty one). A failed load keeps what was there and
  // says so, with a retry — it never writes the empty state over it.
  const [requests, setRequests] = usePaintState<ChangeRequest[]>('build:requests', [])
  const [branches, setBranches] = usePaintState<SelfmodBranch[]>('build:branches', [])
  const [loadError, setLoadError] = useState<string | null>(null)
  const [canReview, setCanReview] = useState(false)
  const [loaded, setLoaded] = useState(false)
  const [kind, setKind] = useState<Kind | 'all'>('all')
  const [stages, setStages] = useState<Set<string>>(new Set())
  const [showCompleted, setShowCompleted] = useState(false)

  const load = useCallback(async () => {
    const failed: string[] = []
    try {
      const r = await listChangeRequests()
      setRequests(r.requests ?? [])
      setCanReview(Boolean(r.can_review))
    } catch (e) {
      // 401/403 is an honest empty; anything else is a load that did not
      // happen, and the cached list (if any) stays on screen.
      if (!isAuthFailure(e)) failed.push('requests')
    }
    try {
      const p = await listSelfmodPending()
      setBranches(p.branches ?? [])
    } catch (e) {
      if (!isAuthFailure(e)) failed.push('branches')
    }
    setLoadError(failed.length ? failed.join(' + ') : null)
    setLoaded(true)
  }, [setRequests, setBranches])

  useEffect(() => { void load() }, [load])

  // One row per piece of work. A request that reached a branch absorbs it, so
  // "3 branches + 3 requests" never reads as six things to do.
  const items: Item[] = useMemo(() => {
    const fromRequests: Item[] = requests.map(r => {
      // Where one click should land. While a request is being worked, that is
      // the build thread — the approval card and the diff live there. Once it
      // is closed, the build thread is over and the conversation it came from
      // is the one worth reopening; a declined row's "task" is the bulk-review
      // sweep (closed eleven at once), which tells the requester nothing.
      const built = WORKING.has(String(r.stage || r.status)) ? r.task_number : null
      const origin = r.origin_task ?? null
      return {
        key: r.request_id,
        kind: 'request',
        title: r.summary,
        stage: String(r.stage || r.status),
        who: r.requester_id,
        at: r.created_at,
        task: built ?? origin ?? r.task_number ?? null,
        origin: origin && origin !== (built ?? origin) ? origin : null,
        branch: r.branch ?? null,
        detail: r.details,
        request: r,
      }
    })
    // Branches are NOT rows here any more. The ship console below renders
    // every pending branch as the card that carries Approve & ship / Retire,
    // so a row for the same branch was the same thing listed twice, titled
    // by its newest commit subject: "merge these into one
    // card per thing". A request that reached a branch stays one row (the
    // card still appears in the console under it). `branches` is kept for
    // the counts so "waiting on you" still means everything waiting.
    const fromBranches: Item[] = []
    const rank: Record<string, number> = {
      awaiting_approval: 0, filed: 1, building: 2, done: 3, declined: 4, withdrawn: 5,
    }
    return [...fromRequests, ...fromBranches].sort((a, b) =>
      (rank[a.stage] ?? 9) - (rank[b.stage] ?? 9) || (b.at ?? 0) - (a.at ?? 0))
  }, [requests, branches])

  /** The status filter, applied without the type tabs — so each tab can count
   *  what it would actually render. */
  const inScope = (i: Item) => {
    if (stages.size) return stages.has(i.stage)
    return showCompleted || !COMPLETED.has(i.stage)
  }
  const visible = items.filter(i => inScope(i) && (kind === 'all' || i.kind === kind))
  const showConsole = kind !== 'request' && (stages.size === 0 || stages.has('awaiting_approval'))

  const unclaimedBranches = branches.filter(
    b => !requests.some(r => r.branch === b.branch)).length
  const countFor = (s: string) => items.filter(i => i.stage === s).length
    + (s === 'awaiting_approval' ? unclaimedBranches : 0)
  const openCount = items.filter(i => !COMPLETED.has(i.stage)).length + unclaimedBranches

  const toggleStage = (s: string) => setStages(prev => {
    const next = new Set(prev)
    next.has(s) ? next.delete(s) : next.add(s)
    return next
  })

  const chip = (on: boolean) => clsx(
    'rounded-pill border px-2.5 py-1 text-2xs font-medium transition-colors',
    on ? 'border-ink bg-ink text-canvas' : 'border-line text-ink-soft hover:border-ink hover:text-ink',
  )

  return (
    <div className="max-w-[46rem]">
      <header className="mb-5">
        <h2 className="text-[17px] font-medium text-ink">Build</h2>
        <p className="mt-1 text-[13px] text-ink-muted">
          Everything in flight on Neo itself — requests people have filed and
          the branches built from them. {openCount} open
          {countFor('awaiting_approval') > 0 && canReview &&
            <>, <span className="font-medium text-amber-deep">
              {countFor('awaiting_approval')} waiting on you
            </span></>}.
        </p>
        {/* Auto-ship is a page-level setting, not part of a filtered view.
            It used to sit inside the ship console, which this page hides on
            the "Build requests" tab and under every status chip but "Waiting
            on you", so the switch vanished depending on a filter. Self-gates:
            renders nothing for anyone the API turns away. */}
        <AutoShipPanel />
      </header>

      {/* Tabs: request type. */}
      <div role="tablist" aria-label="Request type"
           className="mb-3 flex items-center gap-1 border-b border-line">
        {([['all', 'All'], ['request', 'Build requests'], ['branch', 'Branches']] as const)
          .map(([k, label]) => (
            <button
              key={k}
              role="tab"
              aria-selected={kind === k}
              onClick={() => setKind(k)}
              className={clsx(
                '-mb-px border-b-2 px-3 py-2 text-[13px] transition-colors',
                kind === k
                  ? 'border-echo-deep font-medium text-ink'
                  : 'border-transparent text-ink-muted hover:text-ink',
              )}
            >
              {label}
              <span className="ml-1.5 text-2xs text-ink-muted">
                {items.filter(i => inScope(i) && (k === 'all' || i.kind === k)).length
                  + (k !== 'request' && showConsole ? unclaimedBranches : 0)}
              </span>
            </button>
          ))}
      </div>

      {/* Status filters. No selection = the default view, which hides
          completed work; picking a status explicitly always honors it. */}
      <div className="mb-4 flex flex-wrap items-center gap-1.5">
        {['awaiting_approval', 'filed', 'building', 'done', 'declined'].map(s => (
          <button key={s} type="button" onClick={() => toggleStage(s)}
                  className={chip(stages.has(s))}>
            {STAGE_LABEL[s]}
            <span className="ml-1 opacity-60">{countFor(s)}</span>
          </button>
        ))}
        {stages.size > 0 ? (
          <button type="button" onClick={() => setStages(new Set())}
                  className="ml-1 text-2xs text-ink-muted underline">
            Clear
          </button>
        ) : (
          <label className="ml-auto flex items-center gap-1.5 text-2xs text-ink-muted">
            <input
              type="checkbox"
              checked={showCompleted}
              onChange={e => setShowCompleted(e.target.checked)}
              className="accent-echo-deep"
            />
            Show completed
          </label>
        )}
      </div>

      {loadError && (
        <div role="alert"
             className="flex items-center justify-between gap-3 rounded-card border border-orange-deep/40 bg-orange-soft/30 px-4 py-3 text-[13px] text-ink">
          <span>Could not refresh {loadError}. {requests.length || branches.length ? 'Showing the last loaded state.' : ''}</span>
          <button type="button" onClick={() => void load()}
                  className="rounded-full border border-line px-3 py-1 text-[12px] font-medium hover:border-ink/40">
            Retry
          </button>
        </div>
      )}

      {loaded && !loadError && visible.length === 0 && !(showConsole && unclaimedBranches > 0) && (
        <p className="rounded-card border border-line bg-paper px-4 py-6 text-center text-[13px] text-ink-muted">
          Nothing open here. Ask Neo for a change in any conversation — if it
          touches Neo itself, it lands here.
        </p>
      )}

      <ul className="flex flex-col gap-2">
        {visible.map(i => (
          <li key={i.key}
              className="rounded-card border border-line bg-paper transition-colors hover:border-ink/25">
            {/* The whole row is the link into the thread:
                "If I could open a chat thread with one click there I could
                just open into it." */}
            <Link
              to={i.task ? `/tasks/${i.task}` : '/settings/build'}
              className={clsx('flex items-start gap-3 px-4 py-3',
                              !i.task && 'pointer-events-none')}
            >
              {i.kind === 'branch'
                ? <GitBranch size={15} weight="bold" className="mt-0.5 shrink-0 text-ink-muted" />
                : <NotePencil size={15} weight="bold" className="mt-0.5 shrink-0 text-ink-muted" />}
              <span className="min-w-0 flex-1">
                <span className="flex flex-wrap items-baseline gap-x-2">
                  <span className="text-[13.5px] font-medium text-ink">{i.title}</span>
                  <span className={clsx('rounded-pill px-1.5 py-0.5 text-[10.5px] font-medium',
                                        stageTone(i.stage))}>
                    {STAGE_LABEL[i.stage] || i.stage}
                  </span>
                </span>
                <span className="mt-1 flex flex-wrap items-baseline gap-x-2 text-2xs text-ink-muted">
                  {canReview && i.who && <span>{i.who}</span>}
                  {i.at && <time>{when(i.at)}</time>}
                  {i.branch && <code className="text-[10.5px]">{i.branch}</code>}
                  {i.task && <span>#{i.task}</span>}
                </span>
              </span>
              {i.task && (
                <span className="mt-0.5 flex shrink-0 items-center gap-1 text-2xs text-ink-muted">
                  Open <ArrowRight size={13} weight="bold" />
                </span>
              )}
            </Link>
            {/* When the work moved to its own thread, the conversation it was
                asked in is still one tap away — that is the thread a requester
                recognizes. Outside the row link so both are real targets. */}
            {(i.origin || i.branch) && (
              <div className="flex flex-wrap gap-x-3 px-4 pb-2.5 pl-[2.1rem]">
                {i.origin && (
                  <Link to={`/tasks/${i.origin}`}
                        className="text-2xs text-ink-muted underline-offset-2 hover:text-ink hover:underline">
                    Asked in #{i.origin}
                  </Link>
                )}
                {/* The branch's own page: steps, gate verdict, files, attempts.
                    Outside the row link — both are real targets. */}
                {i.branch && (
                  <Link to={`/settings/build/${i.branch}`}
                        className="text-2xs text-ink-muted underline-offset-2 hover:text-ink hover:underline">
                    Promotion page
                  </Link>
                )}
              </div>
            )}
            {/* Review/withdraw stay on the row so the list is also the queue. */}
            {i.request && (
              <ChangeRequestActions
                request={i.request} canReview={canReview} onChanged={load} />
            )}
          </li>
        ))}
      </ul>

      {/* The ship console IS the branches section: one card per pending
          branch, with the buttons. Super-admin only; nothing for anyone else. */}
      {showConsole && <NeoUpdates autoShip={false} />}

      {/* Where the gate runs its suites. Self-gates: the API turns away
          anyone below super admin and the section renders nothing. */}
      <GateSettings />
    </div>
  )
}
