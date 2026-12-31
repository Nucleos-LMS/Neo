import { useCallback, useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { Link } from 'react-router-dom'
import { ArrowClockwise, CheckCircle, Warning, ShieldCheck } from '@phosphor-icons/react'
import {
  listSelfmodPending, listSelfmodHistory, promoteSelfmod, promoteSelfmodBatch,
  resolveSelfmod, retireSelfmod,
  type SelfmodBranch, type SelfmodPromotion, type SelfmodResolveAsk,
} from '../lib/api'
import { outcomeLabel, outcomeTone, rowIsInert, touchedStamp } from '../lib/selfmod'
import { LivePromotionSteps } from './PromotionSteps'
import { AutoShipPanel } from './AutoShipPanel'

/**
 * Approve and ship Neo's fixes to itself — the UI half of the approval gate.
 *
 * The gate has existed and worked correctly: no approval on
 * record, no ship. What it lacked was any way to approve that wasn't an SSH
 * session and a pasted command, so fixes sat written, tested and pushed for
 * days ("is this the last terminal code for me?").
 *
 * BATCH ("if there's 12 and I wanna approve all, that
 * should be one click"): every branch gets a checkbox, pre-selected when it
 * is shippable, and ONE button approves the whole selection. The server still
 * records a per-branch, per-commit approval, but the engine merges the ticked
 * branches into ONE candidate, runs the tests once and restarts once; it
 * falls back to shipping one at a time only when that combined run is red.
 * Deselecting is how you hold something out. The per-branch button stays for
 * shipping exactly one thing.
 *
 * Two things make this different from an ordinary settings panel:
 *
 *  - APPROVING RESTARTS THE SERVER THIS PAGE TALKS TO. The promotion merges,
 *    restarts neo-web, then polls /healthz. So the fetches below LARKL
 *    fail for ~10-30s mid-flight, and a failed fetch here means "still
 *    restarting", not "it broke". Treating a network error as failure would
 *    show a scary red box every single successful ship.
 *  - it is super-admin only. A 403 renders NOTHING rather than an error: for
 *    everyone else this panel simply does not exist.
 */

const POLL_MS = 4000
// While nothing of ours is in flight the panel still has to stay true: a
// promotion can be started from the thread card, another device or a
// terminal. Watching the ledger is one SQLite read (cheap enough for 5s);
// /pending fetches origin, so it is reloaded only when the ledger moves —
// plus a slow beat so a branch pushed while the page sits open shows up.
const LEDGER_POLL_MS = 5000
const IDLE_RELOAD_MS = 60000
// What "recently" means in the history list. Three rows of bare shas told
// The owner nothing; this is deep enough to cover a day of shipping.
const HISTORY_ROWS = 20
const SHIP_TIMEOUT_MS = 5 * 60 * 1000
// A batch ships sequentially and each branch runs the suite twice — budget
// generously per branch rather than flatly, or a 6-branch batch would always
// "time out" while working fine.
const BATCH_TIMEOUT_PER_BRANCH_MS = 30 * 60 * 1000

type BatchOutcome = { status: string; detail?: string | null }

type Phase =
  | { k: 'loading' }
  | { k: 'hidden' }                                    // not a super admin
  | { k: 'idle' }
  | { k: 'shipping'; branch: string; since: number }
  | { k: 'done'; row: SelfmodPromotion }
  | { k: 'batch'; branches: string[]; since: number; outcomes: Record<string, BatchOutcome> }
  | { k: 'batchDone'; branches: string[]; outcomes: Record<string, BatchOutcome> }
  | { k: 'error'; message: string; branch?: string; asked?: number; asking?: boolean }

function _isForbidden(e: unknown): boolean {
  const s = (e as { status?: number } | null)?.status
  return s === 403 || s === 401
}

/** A fetch failure while Neo restarts is EXPECTED, not an error. */
function _isRestartBlip(e: unknown): boolean {
  const s = (e as { status?: number } | null)?.status
  return s === 0 || s === 502 || s === 503 || s === 504
}

function _shippable(b: SelfmodBranch): boolean {
  return b.commits.every(c => c.authorized_by) && !b.already_landed && !b.shipping
}

/** The promotion ledger as one string: any row appearing, changing status or
 *  settling changes it. Cheaper to compare than to diff rows, and it is the
 *  exact signal "reload the branch list now". */
function ledgerMark(rows: SelfmodPromotion[]): string {
  return rows.map(r => `${r.id}:${r.status}:${r.decided_at ?? 0}`).join(',')
}

/** The server refusing because this branch is ALREADY shipping is not a
 *  failure — it is confirmation the thing you asked for is happening. */
function _isAlreadyShipping(e: unknown): boolean {
  const p = (e as { payload?: { error?: string } } | null)?.payload
  return p?.error === 'already_shipping'
}

const SETTLED = new Set(['promoted', 'rolled_back', 'refused', 'retired', 'superseded', 'killed'])

/** `autoShip={false}` when the host page renders <AutoShipPanel /> itself,
 *  outside anything it filters away (BuildPage). */
export function NeoUpdates({ autoShip = true }: { autoShip?: boolean } = {}) {
  const [phase, setPhase] = useState<Phase>({ k: 'loading' })
  const [branches, setBranches] = useState<SelfmodBranch[]>([])
  const [deployBranch, setDeployBranch] = useState('')
  const [recent, setRecent] = useState<SelfmodPromotion[]>([])
  // Checkbox state. Every branch starts selected the first time it is seen
  // (the common case is "ship it all"); a deselection survives reloads —
  // holding something out must not be undone by a background refresh.
  const [selected, setSelected] = useState<Set<string>>(new Set())
  // "Ask Neo to resolve" for a refusal that is no longer the LIVE tap.
  // The error banner above only exists while this page holds the failed tap
  // in state — reload, or let the detached promotion runner refuse in the
  // background, and the offer is gone, leaving refusals in the history list
  // with no way to ask Neo to unstick them. So the offer lives on the ROW too, which is
  // where a refusal is still visible tomorrow.
  //
  // Keyed BY BRANCH, and seeded from the server. It was one nullable slot,
  // which meant the page could only remember the last branch asked about:
  // tapping row B erased row A's "Handed to Neo in #N" and put A's button
  // straight back. That invites repeated taps alternating between two
  // branches, each one spawning an identical refusal turn. Local state also
  // died on reload, and the
  // refusals that matter land minutes later from a detached runner — so the
  // record is the server's `resolve_asks`, and this map only ever ADDS the
  // in-flight tap the server has not answered yet.
  const [rowAsk, setRowAsk] = useState<Record<string, {
    asking?: boolean; task?: number; error?: string
  }>>({})
  const [serverAsks, setServerAsks] = useState<Record<string, SelfmodResolveAsk>>({})
  const seen = useRef<Set<string>>(new Set())
  const timer = useRef<number | null>(null)
  const ledger = useRef<string | null>(null)

  /** This branch's live hand-off: the server's record of the tap, or the one
   *  this page is still waiting on. Either answer means "Neo has it" — so
   *  the row shows that instead of a button, and a second tap posts nothing. */
  const askedFor = (branch: string): { asking?: boolean; task?: number; at?: number } | null => {
    const local = rowAsk[branch]
    if (local?.asking) return { asking: true }
    const server = serverAsks[branch]
    if (server) return { task: server.task_number ?? local?.task, at: server.asked_at }
    return local?.task ? { task: local.task } : null
  }

  const load = useCallback(async () => {
    try {
      const [p, h] = await Promise.all([listSelfmodPending(), listSelfmodHistory()])
      const bs = p.branches ?? []
      setBranches(bs)
      setDeployBranch(p.deploy_branch ?? '')
      const rows = h.promotions ?? []
      setServerAsks(h.resolve_asks ?? {})
      ledger.current = ledgerMark(rows)
      setRecent(rows.slice(0, HISTORY_ROWS))
      setSelected(cur => {
        const next = new Set<string>()
        for (const b of bs) {
          if (!_shippable(b)) continue
          if (seen.current.has(b.branch) ? cur.has(b.branch) : true) next.add(b.branch)
        }
        for (const b of bs) seen.current.add(b.branch)
        return next
      })
      // Only the FIRST load decides the phase. A background reload used to
      // reset everything else to idle, which wiped the promoted banner a
      // second after it appeared and would now erase a refusal the human has
      // not read yet. A message here ends when the human acts, not when a
      // poll lands.
      setPhase(cur => (cur.k === 'loading' ? { k: 'idle' } : cur))
    } catch (e) {
      if (_isForbidden(e)) { setPhase({ k: 'hidden' }); return }
      if (_isRestartBlip(e)) return               // mid-restart; keep what we have
      setPhase({ k: 'error', message: (e as Error)?.message || 'Could not load' })
    }
  }, [])

  useEffect(() => { void load() }, [load])

  // While shipping ONE branch, poll history until its row settles.
  useEffect(() => {
    if (phase.k !== 'shipping') return
    const tick = async () => {
      if (Date.now() - phase.since > SHIP_TIMEOUT_MS) {
        setPhase({ k: 'error', message:
          'Still working after five minutes. Check tools/neo_promote.py output on the box.' })
        return
      }
      try {
        const h = await listSelfmodHistory()
        const row = (h.promotions ?? []).find(
          r => r.branch === phase.branch &&
               (r.status === 'promoted' || r.status === 'rolled_back'))
        if (row) { setPhase({ k: 'done', row }); void load(); return }
      } catch (e) {
        if (!_isRestartBlip(e)) {
          setPhase({ k: 'error', message: (e as Error)?.message || 'Lost track of the promotion' })
          return
        }
        // else: Neo is restarting — that IS the happy path here.
      }
      timer.current = window.setTimeout(tick, POLL_MS)
    }
    timer.current = window.setTimeout(tick, POLL_MS)
    return () => { if (timer.current) window.clearTimeout(timer.current) }
  }, [phase, load])

  // While a BATCH ships, poll history and settle each branch as its row lands.
  // The runner goes strictly in order, so "the first branch with no outcome"
  // is the one shipping right now.
  useEffect(() => {
    if (phase.k !== 'batch') return
    const tick = async () => {
      if (Date.now() - phase.since > phase.branches.length * BATCH_TIMEOUT_PER_BRANCH_MS) {
        setPhase({ k: 'batchDone', branches: phase.branches, outcomes: {
          ...phase.outcomes,
          ...Object.fromEntries(phase.branches
            .filter(b => !phase.outcomes[b])
            .map(b => [b, { status: 'lost', detail:
              'no outcome recorded in time — check journalctl -u "echo-promote-batch-*"' }])),
        } })
        void load()
        return
      }
      try {
        const h = await listSelfmodHistory()
        const sinceSecs = Math.floor(phase.since / 1000) - 60
        const outcomes = { ...phase.outcomes }
        for (const b of phase.branches) {
          if (outcomes[b]) continue
          const row = (h.promotions ?? []).find(
            r => r.branch === b && SETTLED.has(r.status) &&
                 ((r.decided_at ?? r.created_at ?? 0) >= sinceSecs))
          if (row) outcomes[b] = { status: row.status, detail: row.detail }
        }
        if (phase.branches.every(b => outcomes[b])) {
          setPhase({ k: 'batchDone', branches: phase.branches, outcomes })
          void load()
          return
        }
        setPhase({ ...phase, outcomes })
      } catch (e) {
        if (!_isRestartBlip(e)) {
          setPhase({ k: 'error', message: (e as Error)?.message || 'Lost track of the batch' })
          return
        }
        // else: a promotion in the batch is restarting Neo — the happy path.
      }
      timer.current = window.setTimeout(tick, POLL_MS)
    }
    timer.current = window.setTimeout(tick, POLL_MS)
    return () => { if (timer.current) window.clearTimeout(timer.current) }
  }, [phase, load])

  const busy = phase.k === 'shipping' || phase.k === 'batch'

  // A promotion this tab did not start is still a promotion. Previously,
  // the panel read /pending exactly once, at mount, so a run
  // started anywhere else — the thread card, a terminal, another device, or
  // this page before a reload — left the button lit and the tile reading
  // "Approves this exact commit". the owner tapped it, got "a promotion of this
  // branch is already running", and the list underneath STILL showed no sign
  // that it was (1:08 PM, selfmod/reminders-timers). The ledger is the
  // cheap thing to watch; when it moves, reload the branch list.
  useEffect(() => {
    if (busy) return                              // the run effects poll already
    let stop = false
    const watch = async () => {
      try {
        const h = await listSelfmodHistory()
        const rows = h.promotions ?? []
        const mark = ledgerMark(rows)
        if (stop || mark === ledger.current) return
        ledger.current = mark
        setRecent(rows.slice(0, HISTORY_ROWS))
        void load()
      } catch { /* restarting or offline — keep what we have */ }
    }
    const ticking = window.setInterval(() => void watch(), LEDGER_POLL_MS)
    // A freshly pushed branch writes no ledger row, so it needs its own beat.
    const reloading = window.setInterval(() => void load(), IDLE_RELOAD_MS)
    return () => { stop = true; window.clearInterval(ticking); window.clearInterval(reloading) }
  }, [busy, load])

  const ship = async (b: SelfmodBranch) => {
    setPhase({ k: 'shipping', branch: b.branch, since: Date.now() })
    try {
      const r = await promoteSelfmod(b.branch, b.sha)
      if (r?.error) {
        setPhase({ k: 'error', message: r.detail || r.error, branch: b.branch })
      }
    } catch (e) {
      if (_isRestartBlip(e)) return               // it started, then restarted
      // "Already shipping" answers the tap: it IS running. Staying in the
      // shipping phase follows the run that is already going, to the same
      // outcome. Showing it as a red refusal with "Ask Neo to resolve" was
      // worse than useless — there is nothing to resolve, and the offer
      // invites a task asking Neo to fix a branch mid-ship.
      if (_isAlreadyShipping(e)) { void load(); return }
      setPhase({ k: 'error', message: (e as Error)?.message || 'Could not start', branch: b.branch })
    }
  }

  const shipBatch = async () => {
    const items = branches
      .filter(b => selected.has(b.branch))
      .map(b => ({ branch: b.branch, sha: b.sha }))
    if (items.length === 0) return
    if (items.length === 1) {
      const b = branches.find(x => x.branch === items[0].branch)
      if (b) { void ship(b); return }
    }
    setPhase({ k: 'batch', branches: items.map(i => i.branch), since: Date.now(), outcomes: {} })
    try {
      const r = await promoteSelfmodBatch(items)
      if (r?.error && !r?.accepted?.length) {
        // Nothing rode the batch: surface the first reason (branch approvals
        // that failed carry their own detail per branch).
        const first = r.skipped?.[0]
        setPhase({ k: 'error',
                   message: first ? `${first.branch}: ${first.detail || first.error}` : (r.detail || r.error),
                   branch: first?.branch })
        return
      }
      // Branches that failed their approval are settled right away, with why;
      // the accepted ones settle as the runner works through them.
      const skipped = Object.fromEntries((r?.skipped ?? []).map(s =>
        [s.branch, { status: s.error === 'already_shipping' ? 'superseded' : 'refused',
                     detail: s.detail || s.error || 'approval failed' }]))
      setPhase(cur => (cur.k === 'batch'
        ? { ...cur, outcomes: { ...cur.outcomes, ...skipped } } : cur))
    } catch (e) {
      if (_isRestartBlip(e)) return               // it started, then restarted
      setPhase({ k: 'error', message: (e as Error)?.message || 'Could not start the batch' })
    }
  }

  // A refusal the human should not be resolving by hand (a conflicting
  // catch-up merge, a commit with no authorizer): hand it back to Neo in the
  // thread the branch came from. The human's part stays one tap.
  const askNeo = async () => {
    if (phase.k !== 'error' || !phase.branch) return
    setPhase({ ...phase, asking: true })
    try {
      const r = await resolveSelfmod(phase.branch, phase.message)
      // already_asked: the server posted nothing because Neo is already on
      // it. Still a yes to the human — show the hand-off, not an error.
      const handed = Boolean(r?.task_number || r?.already_asked)
      setPhase({ ...phase, asking: false, asked: r?.task_number,
                 message: handed ? phase.message : (r?.detail || r?.error || phase.message) })
      void load()
    } catch (e) {
      setPhase({ ...phase, asking: false, message: `${phase.message}\n\n${(e as Error)?.message || 'Could not hand this to Neo'}` })
    }
  }

  // Same engine as the banner's button, addressed by row instead of by the
  // phase this page happens to be holding.
  const askNeoFor = async (r: SelfmodPromotion) => {
    if (askedFor(r.branch)) return          // already in flight — do not re-post
    setRowAsk(cur => ({ ...cur, [r.branch]: { asking: true } }))
    const settle = (v: { asking?: boolean; task?: number; error?: string }) =>
      setRowAsk(cur => ({ ...cur, [r.branch]: v }))
    try {
      const out = await resolveSelfmod(r.branch, r.detail || 'the promotion gate refused this branch')
      // `already_asked` is the server saying the branch is in flight and it
      // posted nothing. That is a SUCCESS for the human: Neo is on it.
      settle(out?.task_number || out?.already_asked
        ? { task: out.task_number }
        : { error: out?.detail || out?.error || 'Could not hand this to Neo' })
      void load()
    } catch (e) {
      settle({ error: (e as Error)?.message || 'Could not hand this to Neo' })
    }
  }

  // Retire is two taps on purpose: the first arms it, the second deletes the
  // branch on origin. No modal — the confirmation is the button itself.
  const [armed, setArmed] = useState<string | null>(null)
  const [retiring, setRetiring] = useState<string | null>(null)
  const retire = async (b: SelfmodBranch) => {
    if (armed !== b.branch) { setArmed(b.branch); return }
    setArmed(null)
    setRetiring(b.branch)
    try {
      const r = await retireSelfmod(b.branch, signalLine(b) || 'retired from Settings')
      if (r?.error) {
        setPhase({ k: 'error', message: r.detail || r.error, branch: b.branch })
      } else {
        // Gone from origin (the server verified) — drop it now, then reload.
        setBranches(bs => bs.filter(x => x.branch !== b.branch))
        await load()
      }
    } catch (e) {
      setPhase({ k: 'error', message: (e as Error)?.message || 'Could not retire', branch: b.branch })
    } finally {
      setRetiring(null)
    }
  }

  // Only a real 403 hides the section. While the first /pending + /history
  // read is in flight (20s+ on prod), the header and the
  // auto-ship panel render anyway: the panel has its own fast read, and
  // hiding it behind the slow list made the "Auto-ship mine" switch take
  // 19.6s to appear.
  if (phase.k === 'hidden') return null

  const header = (
    <>
      <h2 className="flex items-center gap-2 text-[15px] font-medium text-ink">
        <ShieldCheck size={16} weight="bold" className="text-ink-muted" />
        Neo&rsquo;s own updates
      </h2>
      <p className="mt-1 text-[13px] text-ink-muted">
        Fixes Neo has written to itself, waiting on your approval. Shipping runs
        the tests, merges, restarts and checks Neo came back healthy — and undoes
        itself if it didn&rsquo;t.
      </p>

      {autoShip && <AutoShipPanel />}
    </>
  )

  if (phase.k === 'loading') {
    return (
      <section className="mt-6 rounded-card border border-line bg-paper p-5">
        {header}
        <p className="mt-3 flex items-center gap-2 text-[13px] text-ink-muted" data-testid="echo-updates-loading">
          <ArrowClockwise size={14} weight="bold" className="shrink-0 animate-spin" />
          Loading Neo&rsquo;s updates…
        </p>
      </section>
    )
  }

  const shippableCount = branches.filter(_shippable).length
  // Runs in flight that are not the one this tab started.
  const inFlight = busy ? [] : branches.filter(b => b.shipping)

  // A branch is STUCK when the newest thing that happened to it was a
  // refusal — three refusals of one branch is one stuck branch, not three
  // buttons, and a branch that was refused and later shipped is done.
  const stuck = stuckRows(recent)

  return (
    <section className="mt-6 rounded-card border border-line bg-paper p-5">
      {header}

      {phase.k === 'error' && (
        <div className="mt-3 flex flex-col gap-2">
          <p className="flex items-start gap-1.5 text-[13px] text-red">
            <Warning size={14} weight="bold" className="mt-0.5 shrink-0" />
            <span className="whitespace-pre-wrap">{phase.message}</span>
          </p>
          {phase.branch && (phase.asked ? (
            <p className="text-[13px] text-ink-soft">
              Handed to Neo in <Link to={`/tasks/${phase.asked}`} className="underline">#{phase.asked}</Link> —
              it will fix <code className="text-[12px]">{phase.branch}</code> and post a fresh approval card there.
            </p>
          ) : (
            <button
              type="button"
              disabled={Boolean(phase.asking)}
              onClick={() => void askNeo()}
              className="self-start rounded-pill border border-line px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-ink disabled:opacity-50"
            >
              {phase.asking ? 'Asking…' : 'Ask Neo to resolve'}
            </button>
          ))}
        </div>
      )}

      {inFlight.length > 0 && (
        <div className="mt-3 flex flex-col gap-1.5 rounded-card border border-line bg-canvas px-3 py-2.5">
          {inFlight.map(b => (
            <span key={b.branch} className="flex items-start gap-2 text-[13px] text-ink-soft">
              <ArrowClockwise size={14} weight="bold" className="mt-0.5 shrink-0 animate-spin text-ink-muted" />
              <span>
                Shipping <code className="text-[12px]">{b.branch}</code> right now
                {b.shipping!.approver ? <> — approved by {b.shipping!.approver}</> : null}{' '}
                <span className="text-ink-muted">
                  ({b.shipping!.sha.slice(0, 7)}, started {shipStamp(b.shipping!.since)})
                </span>. It finishes on its own; approving again would ship nothing.
              </span>
            </span>
          ))}
        </div>
      )}

      {phase.k === 'shipping' && (
        <div className="mt-3 flex items-center gap-2 rounded-card border border-line bg-canvas px-3 py-2.5">
          <ArrowClockwise size={14} weight="bold" className="shrink-0 animate-spin text-ink-muted" />
          <span className="text-[13px] text-ink-soft">
            Shipping <code className="text-[12px]">{phase.branch}</code> — running tests,
            then Neo restarts. This page will go quiet for a few seconds; that&rsquo;s expected.
          </span>
        </div>
      )}

      {(phase.k === 'batch' || phase.k === 'batchDone') && (
        <div className="mt-3 flex flex-col gap-1.5 rounded-card border border-line bg-canvas px-3 py-2.5">
          <div className="flex items-center gap-2">
            {phase.k === 'batch'
              ? <ArrowClockwise size={14} weight="bold" className="shrink-0 animate-spin text-ink-muted" />
              : <CheckCircle size={15} weight="bold" className="shrink-0 text-sage-deep" />}
            <span className="text-[13px] text-ink-soft">
              {phase.k === 'batch'
                ? <>Shipping {phase.branches.length} updates as one candidate — tests run once,
                    Neo restarts once (one at a time only if the combined run fails). This page
                    will go quiet during the restart; that&rsquo;s expected.</>
                : <>Batch finished — {Object.values(phase.outcomes).filter(
                    o => o.status === 'promoted' || o.status === 'superseded').length} of {phase.branches.length} promoted.</>}
            </span>
          </div>
          <ul className="flex flex-col gap-1">
            {phase.branches.map((name, i) => {
              const o = phase.outcomes[name]
              const current = phase.k === 'batch' && !o &&
                phase.branches.slice(0, i).every(prev => phase.outcomes[prev])
              return (
                <li key={name} className="flex items-baseline gap-2 text-[12.5px]">
                  <span className={clsx('shrink-0 font-medium',
                    o ? outcomeTone(o.status) : 'text-ink-muted')}>
                    {o ? outcomeLabel(o.status).toLowerCase()
                      : current ? 'shipping…' : 'queued'}
                  </span>
                  <code className="min-w-0 truncate text-[11.5px] text-ink-soft">{name}</code>
                  {o?.detail && o.status !== 'promoted' && (
                    <span className="min-w-0 truncate text-2xs text-ink-muted" title={o.detail ?? undefined}>
                      {o.detail}
                    </span>
                  )}
                </li>
              )
            })}
          </ul>
        </div>
      )}

      {phase.k === 'done' && (
        <div className={clsx(
          'mt-3 flex items-start gap-2 rounded-card border px-3 py-2.5',
          phase.row.status === 'promoted'
            ? 'border-line bg-canvas' : 'border-red/40 bg-red/5',
        )}>
          {phase.row.status === 'promoted'
            ? <CheckCircle size={15} weight="bold" className="mt-0.5 shrink-0 text-sage-deep" />
            : <Warning size={15} weight="bold" className="mt-0.5 shrink-0 text-red" />}
          <span className="text-[13px] text-ink-soft">
            {phase.row.status === 'promoted'
              ? <><b className="text-sage-deep">Promoted</b> — live and healthy.{' '}
                  <span className="text-ink-muted">{phase.row.detail}</span></>
              : <><b className="text-red">Rolled back.</b> Neo came back unhealthy, so it
                  returned to the previous version. {phase.row.detail}</>}
          </span>
        </div>
      )}

      {branches.length === 0 && phase.k === 'idle' && (
        <p className="mt-3 text-[13px] text-ink-muted">
          Nothing waiting — Neo is running everything that&rsquo;s been approved
          {deployBranch && <> (<code className="text-[12px]">{deployBranch}</code>)</>}.
        </p>
      )}

      {branches.length > 1 && (
        <div className="mt-3 flex flex-wrap items-center gap-2 rounded-card border border-line bg-canvas px-3 py-2.5">
          <button
            type="button"
            disabled={busy || selected.size === 0}
            onClick={() => void shipBatch()}
            className="rounded-pill bg-echo-deep px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-on-echo-deep disabled:opacity-50"
          >
            Approve &amp; ship selected ({selected.size})
          </button>
          <span className="text-2xs text-ink-muted">
            Merges the ticked branches into one candidate — tests run once, Neo restarts
            once. It ships them one at a time only if that combined run fails. Untick
            anything to hold it out.
          </span>
          <button
            type="button"
            disabled={busy}
            onClick={() => setSelected(cur =>
              cur.size > 0 ? new Set() : new Set(branches.filter(_shippable).map(b => b.branch)))}
            className="ml-auto rounded-pill border border-line px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-ink-muted disabled:opacity-50"
          >
            {selected.size > 0 ? 'Select none' : `Select all (${shippableCount})`}
          </button>
        </div>
      )}

      {branches.map(b => {
        const unauthorized = b.commits.filter(c => !c.authorized_by).length
        return (
          <div key={b.branch}
               className="mt-3 flex flex-col gap-2 rounded-card border border-line bg-canvas px-3 py-3">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <label className="flex min-w-0 cursor-pointer items-baseline gap-2">
                {branches.length > 1 && (
                  <input
                    type="checkbox"
                    checked={selected.has(b.branch)}
                    disabled={busy || unauthorized > 0 || !!b.shipping}
                    onChange={() => setSelected(cur => {
                      const next = new Set(cur)
                      if (next.has(b.branch)) next.delete(b.branch)
                      else next.add(b.branch)
                      return next
                    })}
                    className="relative top-[1px] size-3.5 shrink-0 accent-echo-deep"
                  />
                )}
              </label>
              {/* The branch opens its promotion page. Outside the label so the
                  tap never doubles as a checkbox toggle. */}
              <Link to={`/settings/build/${b.branch}`}
                    className="min-w-0 underline-offset-2 hover:underline">
                <code className="text-[12.5px] text-ink">{b.branch}</code>
              </Link>
              <span className="text-2xs text-ink-muted">
                {b.commits.length} commit{b.commits.length === 1 ? '' : 's'} · {b.sha.slice(0, 7)}
              </span>
            </div>
            <ul className="flex flex-col gap-1">
              {b.commits.map(c => (
                <li key={c.sha} className="flex items-start gap-1.5 text-[12.5px] text-ink-soft">
                  <span className="mt-[3px] size-1 shrink-0 rounded-full bg-ink-muted/50" />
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
            <p className="text-2xs text-ink-muted">
              {b.last_commit_at ? <>last touched {touchedStamp(b.last_commit_at)} · </> : null}
              {b.task_number
                ? <>from <Link to={`/tasks/${b.task_number}`} className="underline">#{b.task_number}</Link></>
                : 'no originating thread on record'}
            </p>
            {b.already_landed && (
              <p className="text-2xs text-sage-deep">
                Everything on this branch is already on the deploy branch — nothing left to ship. Retire it.
              </p>
            )}
            {(b.stale_files?.length ?? 0) > 0 && (
              <p className="text-2xs text-red">
                {b.stale_files!.length} file{b.stale_files!.length === 1 ? '' : 's'} it changes {b.stale_files!.length === 1 ? 'has' : 'have'} since
                been rewritten on the deploy branch ({b.stale_files!.slice(0, 3).join(', ')}{b.stale_files!.length > 3 ? ', …' : ''}) —
                approving will hit a conflict.
              </p>
            )}
            {(b.new_modules?.length ?? 0) > 0 && (
              <p className="text-2xs text-red">
                Adds new module{b.new_modules!.length === 1 ? '' : 's'} ({b.new_modules!.join(', ')}). A tool for one
                org is an app, not code — the gate will refuse unless a commit says why this is platform code.
              </p>
            )}
            {(b.behind ?? 0) > 0 && (
              <p className="text-2xs text-ink-muted">
                Behind the deploy branch by {b.behind} commit{b.behind === 1 ? '' : 's'} — approving merges
                the deploy branch into it first, signed by you. A conflict refuses instead.
              </p>
            )}
            {unauthorized > 0 && (
              <p className="text-2xs text-red">
                {unauthorized} commit{unauthorized === 1 ? ' does' : 's do'} not record who
                asked for the change. Shipping will be refused.
              </p>
            )}
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={busy || unauthorized > 0 || !!b.shipping}
                onClick={() => void ship(b)}
                className="rounded-pill bg-echo-deep px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-on-echo-deep disabled:opacity-50"
              >
                {b.shipping ? 'Shipping…' : 'Approve & ship'}
              </button>
              <span className="text-2xs text-ink-muted">
                {b.shipping
                  ? `Already approved — ${b.shipping.sha.slice(0, 7)} is shipping now.`
                  : 'Approves this exact commit — a new push needs a fresh yes.'}
              </span>
              <button
                type="button"
                disabled={busy || retiring === b.branch}
                onClick={() => void retire(b)}
                className={clsx(
                  'ml-auto rounded-pill border px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide disabled:opacity-50',
                  armed === b.branch ? 'border-red bg-red/10 text-red' : 'border-line text-ink-muted',
                )}
              >
                {retiring === b.branch ? 'Retiring…' : armed === b.branch ? 'Confirm retire' : 'Retire'}
              </button>
            </div>
            {/* While it ships, the engine's own steps — the card shows live
                progress without opening the promotion page. */}
            {b.shipping && <LivePromotionSteps branch={b.branch} />}
          </div>
        )
      })}

      {recent.length > 0 && (
        <div className="mt-4 border-t border-line pt-3">
          <p className="text-2xs font-semibold uppercase tracking-wide text-ink-muted">
            Recently shipped
          </p>
          <ul className="mt-2 flex flex-col gap-2">
            {recent.map(r => (
              <li key={r.id} className={clsx(
                'text-2xs leading-snug text-ink-muted',
                // Dimmed as a whole when nothing shipped. Previously,
                // every row wore the same first-commit subject, so the batch
                // PROMOTED at 10:29 and the stale duplicate RETIRED at 11:48
                // were two near-identical lines on one branch.
                rowIsInert(r.status) && 'opacity-60',
              )}>
                <div className="flex items-baseline gap-2">
                  <span className={clsx('shrink-0 font-medium', outcomeTone(r.status))}>
                    {outcomeLabel(r.status)}
                  </span>
                  {/* The BRANCH is the row's identity — a commit subject is
                      not unique across a branch's outcomes. */}
                  <Link to={`/settings/build/${r.branch}`}
                        className="min-w-0 flex-1 truncate underline-offset-2 hover:underline">
                    <code className={clsx('text-[11.5px]',
                      rowIsInert(r.status) ? 'text-ink-soft line-through decoration-ink-muted/40' : 'text-ink')}
                      title={r.branch}>{r.branch}</code>
                  </Link>
                  <span className="shrink-0">
                    {typeof r.commit_count === 'number' && r.commit_count > 0
                      ? <>{r.commit_count} commit{r.commit_count === 1 ? '' : 's'}</>
                      : null}
                  </span>
                  <time
                    className="shrink-0 tabular-nums"
                    dateTime={new Date(stampOf(r) * 1000).toISOString()}
                    title={new Date(stampOf(r) * 1000).toLocaleString()}
                  >{shipStamp(stampOf(r))}</time>
                </div>
                {/* What was in it, as secondary detail — never as the row's
                    headline. Legacy rows carry no `commits`; their title is
                    still better than nothing. */}
                {(r.commits?.length ?? 0) > 0 ? (
                  <p className="mt-0.5 min-w-0 truncate text-ink-soft"
                     title={r.commits!.join('\n')}>
                    {r.commits!.join(' · ')}
                    {typeof r.commit_count === 'number' && r.commit_count > r.commits!.length
                      && <> · +{r.commit_count - r.commits!.length} more</>}
                  </p>
                ) : (r.title || null) && (
                  <p className="mt-0.5 min-w-0 truncate text-ink-soft">{r.title}</p>
                )}
                <div className="mt-0.5 flex flex-wrap items-baseline gap-x-2 opacity-80">
                  <code className="text-[11px]">{r.sha.slice(0, 7)}</code>
                  <span>{r.approver}</span>
                  {r.status !== 'promoted' && shortDetail(r) && (
                    <span className="min-w-0 basis-full truncate" title={r.detail!}>
                      {shortDetail(r)}
                    </span>
                  )}
                </div>
                {stuck.has(r.id) && (() => {
                  const ask = askedFor(r.branch)
                  const err = rowAsk[r.branch]?.error
                  return (
                    <div className="mt-1">
                      {ask && !ask.asking ? (
                        <span className="text-ink-soft">
                          Neo is resolving this
                          {ask.task ? <>{' '}in{' '}
                            <Link to={`/tasks/${ask.task}`} className="underline">#{ask.task}</Link>
                          </> : null}
                          {ask.at ? ` — asked ${shipStamp(ask.at)}` : null}. It will post a fresh
                          approval card there.
                        </span>
                      ) : (
                        <>
                          <button
                            type="button"
                            disabled={Boolean(ask?.asking)}
                            onClick={() => void askNeoFor(r)}
                            className="rounded-pill border border-line px-2.5 py-1 text-2xs font-semibold uppercase tracking-wide text-ink disabled:opacity-50"
                          >
                            {ask?.asking ? 'Asking…' : 'Ask Neo to resolve'}
                          </button>
                          {err && <span className="ml-2 text-red">{err}</span>}
                        </>
                      )}
                    </div>
                  )
                })()}
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  )
}


/** Row ids whose branch is still stuck on a refusal: the NEWEST row for that
 * branch is a refusal. Scanning newest-first and keeping only the first row
 * per branch is what keeps one stuck branch from sprouting a button on every
 * one of its past refusals (the screenshot that prompted this had the same
 * branch refused three times in two hours). */
function stuckRows(rows: SelfmodPromotion[]): Set<number> {
  const settled = new Set<string>()
  const out = new Set<number>()
  for (const r of rows) {
    if (settled.has(r.branch)) continue
    settled.add(r.branch)
    if (r.status === 'refused') out.add(r.id)
  }
  return out
}


/** When it settled, else when it was asked for — an approval still in flight
 * has no decided_at, and showing 1970 for it would be worse than nothing. */
function stampOf(r: SelfmodPromotion): number {
  return r.decided_at || r.created_at
}

/** Short enough for a phone, unambiguous across days: a clock time for today,
 * a dated one before that. The full local timestamp rides in the tooltip. */
function shipStamp(epoch: number): string {
  const d = new Date(epoch * 1000)
  const today = new Date()
  const sameDay = d.toDateString() === today.toDateString()
  return d.toLocaleString(undefined, sameDay
    ? { hour: 'numeric', minute: '2-digit' }
    : { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
}

/** Why it did not ship, with the noise cut. A refusal opens with the branch
 * name ("selfmod/x-2026-09-20 is behind origin/…"), which on a phone fills
 * the whole line and truncates away the actual reason. */
function shortDetail(r: SelfmodPromotion): string {
  const d = (r.detail || '').trim()
  return d.startsWith(r.branch) ? d.slice(r.branch.length).trim() : d
}

function signalLine(b: SelfmodBranch): string {
  const parts: string[] = []
  if (b.last_commit_at) parts.push(`last touched ${touchedStamp(b.last_commit_at)}`)
  parts.push(b.task_number ? `from #${b.task_number}` : 'no originating thread on record')
  return parts.join(' · ')
}
