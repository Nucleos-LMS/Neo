import { asShown } from '../../lib/shownCard'
import { useEffect, useState } from 'react'
import { CardFooter } from './CardChrome'
import {
  PaperPlaneTilt,
  Calendar,
  Clock,
  MapPin,
  VideoCamera,
  Hash,
  At,
  CheckCircle,
  ArrowSquareOut,
  ShieldCheck,
  ArrowClockwise,
  Warning,
  ShoppingCart,
  Plus,
  Minus,
  Trash,
  XCircle,
} from '@phosphor-icons/react'
import clsx from 'clsx'
import { Link, useInRouterContext } from 'react-router-dom'
import type { DraftMeta, DraftSendSnapshot, SelfmodCardStatus, DraftPatch, Contact, SlackChannelOption } from '../../lib/api'
import { decideAccessRequest, updateDraft, getDraftStatus, resolveSelfmod, retireSelfmod, stageSelfmod, postMessage, searchContacts, listSlackChannels } from '../../lib/api'
import { autoShipHoldText, cardHeadline, touchedStamp } from '../../lib/selfmod'
import { eventFacts, lengthInWords } from '../../lib/eventFacts'
import { mailPeople, type MailPerson } from '../../lib/mailAddress'
import { startPoll } from '../../lib/poll'
import { detectPlatform } from '../../lib/platform'
import { EditableEmailDraftCard } from './EditableEmailDraftCard'
import { ScheduleCard } from './ScheduleCard'
import { SelfDriveCard } from './SelfDriveCard'
import { EditableChatDraftCard } from './EditableChatDraftCard'
import { EditableBufferDraftCard } from './EditableBufferDraftCard'
import { ProgressCard } from './ProgressCard'
import { AppCard } from './AppCard'
import { OtpCard } from './OtpCard'

/**
 * Read-only display of a draft (email / slack / calendar) in the mock's
 * artifact visual treatment, with a real Send button wired to the API.
 *
 * Inline editing + entity pills are a LATER phase — this renders whatever
 * the backend provides and degrades gracefully when fields are missing.
 */
export function DraftCard({
  meta,
  sending,
  sent,
  onSend,
  taskNumber,
  draftId,
}: {
  meta: DraftMeta | undefined
  sending: boolean
  sent: boolean
  onSend: () => void
  taskNumber?: number | string
  draftId?: string
}) {
  const type = (meta?.type ?? 'email').toLowerCase()
  if (type === 'buffer') return <BufferDraftCard meta={meta} sending={sending} sent={sent} onSend={onSend} />
  if (type === 'youtube') return <YouTubeDraftCard meta={meta} sending={sending} sent={sent} onSend={onSend} />
  if (type === 'slack') return <SlackDraftCard meta={meta} sending={sending} sent={sent} onSend={onSend} taskNumber={taskNumber} draftId={draftId} />
  if (type === 'access_request') return <AccessRequestDraftCard meta={meta} sending={sending} sent={sent} onSend={onSend} />
  if (type === 'share') return <ShareDraftCard meta={meta} sending={sending} sent={sent} onSend={onSend} />
  if (type === 'social_delete' || type === 'social-delete') return <SocialDeleteDraftCard meta={meta} sending={sending} sent={sent} onSend={onSend} />
  if (['calendar', 'event', 'meeting', 'invite'].includes(type)) return <CalendarDraftCard meta={meta} sending={sending} sent={sent} onSend={onSend} taskNumber={taskNumber} draftId={draftId} />
  if (type === 'cart') return <CartDraftCard meta={meta} sending={sending} sent={sent} onSend={onSend} taskNumber={taskNumber} />
  if (type === 'selfmod') return <SelfmodDraftCard meta={meta} sending={sending} sent={sent} onSend={onSend} taskNumber={taskNumber} draftId={draftId} />
  if (type === 'progress' || type === 'status') return <ProgressCard meta={meta} taskNumber={taskNumber} />
  if (type === 'app') return <AppCard meta={meta} />
  if (type === 'otp') return <OtpCard meta={meta} />
  return <EmailDraftCard meta={meta} sending={sending} sent={sent} onSend={onSend} />
}

/* ----- self-modification approval card ----- */

const SELFMOD_TERMINAL = new Set(['promoted', 'rolled_back', 'retired', 'superseded'])
// 'killed' is deliberately NOT terminal: the card keeps polling so a re-tap's
// fresh run replaces it, and the Approve button stays offered below.
const SELFMOD_IN_FLIGHT = new Set(['approved', 'queued', 'caught_up', 'approval_carried', 'gates_passed', 'promoting',
  'launched', 'tests_queued', 'tests_still_queued', 'suite_running'])

/**
 * The approval gate as a card in the thread. Its Send is the super admin's approval — the
 * same POST the Settings panel makes — and the card follows the promotion
 * through the engine's ledger: shipping → shipped / rolled back / refused. A
 * refusal offers "Ask Neo to resolve", which posts the reason back into the
 * thread as a turn for Neo, so the human's part stays one tap.
 */
function SelfmodDraftCard({ meta, sending, onSend, taskNumber, draftId }: CardProps) {
  const branch = String(meta?.branch ?? '')
  const commits = Array.isArray(meta?.commits) ? (meta.commits as unknown[]).map(String) : []
  const count = typeof meta?.commit_count === 'number' ? (meta.commit_count as number) : commits.length
  const shaShort = String(meta?.sha ?? '').slice(0, 7)
  const [live, setLive] = useState<SelfmodCardStatus | null>(null)
  const [asking, setAsking] = useState(false)
  // The tap this card is still holding. The RECORD is the server's
  // `resolve_ask` below — local state died on every reload and in every
  // other tab, so a dead refusal kept re-offering its button and a second
  // tap posted a second identical turn (16 of them in an earlier task).
  // This only covers the moment before the next poll.
  const [asked, setAsked] = useState<{ task?: number } | null>(null)
  const [askErr, setAskErr] = useState<string | null>(null)

  const status = live?.status ?? (meta?.approved_by ? 'approved' : 'waiting')
  const terminal = SELFMOD_TERMINAL.has(status)
  // Server memory first, this card's own tap second. The server expires the
  // ask as soon as the ledger moves on, so a branch refused AGAIN is still
  // one tap from being handed back.
  const handedTo = live?.resolve_ask?.task_number ?? asked?.task ?? null
  const handed = Boolean(live?.resolve_ask || asked)

  useEffect(() => {
    if (!taskNumber || !draftId || terminal) return
    // Through startPoll: one poll in flight, bounded, page-wide
    // cap — stacked hung polls starved the message box during the Graph
    // outage. A failed poll keeps the last known state.
    const h = startPoll(async signal => {
      const s = await getDraftStatus(taskNumber, draftId, signal)
      if (s.selfmod) setLive(s.selfmod)
    }, { intervalMs: 5000 })
    return h.stop
  }, [taskNumber, draftId, terminal])

  const [retireArmed, setRetireArmed] = useState(false)
  const [retiring, setRetiring] = useState(false)
  async function retireIt() {
    if (!retireArmed) { setRetireArmed(true); return }
    setRetiring(true)
    try {
      const r = await retireSelfmod(branch, 'retired from the thread card')
      if (r?.ok) setLive(l => ({ ...(l ?? { status: 'retired', can_approve: true }), status: 'retired' }))
      else setAskErr(r?.detail || r?.error || 'Could not retire')
    } catch (e) {
      setAskErr(e instanceof Error ? e.message : 'Could not retire')
    } finally {
      setRetiring(false)
      setRetireArmed(false)
    }
  }

  const [stagingBusy, setStagingBusy] = useState(false)
  const [stageErr, setStageErr] = useState<string | null>(null)
  // Staging is a single slot — when another branch holds it the server answers
  // 409 staging_occupied and the button becomes a "deploy anyway" confirm
  // naming whose work would be bumped (two streams stomped each other).
  const [occupied, setOccupied] = useState<{ branch?: string; requested_by?: string | null } | null>(null)
  const stagingRun = live?.staging ?? null
  const stagingInFlight = stagingBusy || stagingRun?.status === 'staging'
  const stagedCurrent = stagingRun?.status === 'staged' && !!stagingRun.sha
    && !!live?.head_sha && stagingRun.sha === live.head_sha
  async function deployToStaging(takeOver = false) {
    setStagingBusy(true)
    setStageErr(null)
    try {
      const r = await stageSelfmod(branch, String(meta?.sha ?? ''), takeOver)
      if (r?.error === 'staging_occupied') setOccupied(r.occupant ?? {})
      else if (!r?.ok) setStageErr(r?.detail || r?.error || 'Could not start the staging deploy')
      else {
        setOccupied(null)
        setLive(l => l ? { ...l, staging: { status: 'staging' } } : l)
      }
    } catch (e) {
      setStageErr(e instanceof Error ? e.message : 'Could not start the staging deploy')
    } finally {
      setStagingBusy(false)
    }
  }

  async function askNeo() {
    setAsking(true)
    setAskErr(null)
    try {
      const r = await resolveSelfmod(branch, live?.detail || '')
      // already_asked: Neo is on it and the server posted nothing. A yes.
      if (r?.task_number || r?.already_asked) setAsked({ task: r?.task_number })
      else setAskErr(r?.detail || r?.error || 'Could not hand this to Neo')
    } catch (e) {
      setAskErr(e instanceof Error ? e.message : 'Could not hand this to Neo')
    } finally {
      setAsking(false)
    }
  }

  const label = (
    <span className="flex items-center gap-1.5">
      <ShieldCheck size={13} weight="bold" /> Neo&rsquo;s own update
    </span>
  )

  // Why auto-ship has not taken it yet, in the viewer's zone.
  const holdText = autoShipHoldText(live?.auto_ship_hold, Date.now() / 1000)

  let footer: React.ReactNode
  if (status === 'promoted') {
    footer = (
      <span className="flex items-center gap-1.5 text-2xs text-sage-deep">
        {/* The old wording never used the word the owner was looking for, so a
            promoted card did not read as promoted. */}
        <CheckCircle size={14} weight="bold" /> <b>Promoted</b> — live and healthy
        {live?.auto_approved
          ? <span className="text-ink-muted">· committed by autopilot</span>
          : live?.approver && <span className="text-ink-muted">· approved by {live.approver}</span>}
      </span>
    )
  } else if (status === 'superseded') {
    footer = (
      <span className="flex items-center gap-1.5 text-2xs text-ink-muted">
        <CheckCircle size={14} weight="bold" /> Already shipped — approved twice, nothing left to do.
      </span>
    )
  } else if (status === 'retired') {
    footer = (
      <span className="text-2xs text-ink-muted">
        Retired{live?.approver && <> by {live.approver}</>} — not shipping.
        {live?.detail && <span> {live.detail}</span>}
      </span>
    )
  } else if (status === 'rolled_back') {
    footer = (
      <span className="flex min-w-0 items-start gap-1.5 text-2xs text-red">
        <Warning size={14} weight="bold" className="mt-0.5 shrink-0" />
        <span className="min-w-0 break-words">Rolled back — Neo came back unhealthy and returned to the previous version.
          {live?.detail && <span className="text-ink-muted"> {live.detail}</span>}</span>
      </span>
    )
  } else if (status === 'refused') {
    footer = (
      <div className="flex min-w-0 flex-col gap-2">
        <span className="flex min-w-0 items-start gap-1.5 text-2xs text-red">
          <Warning size={14} weight="bold" className="mt-0.5 shrink-0" />
          <span className="min-w-0 whitespace-pre-wrap break-words">
            {live?.detail || 'The gate refused this branch.'}
          </span>
        </span>
        {handed ? (
          <span className="text-2xs text-ink-soft">
            Neo is resolving this
            {handedTo ? <>{' '}in{' '}
              <Link to={`/tasks/${handedTo}`} className="underline">#{handedTo}</Link></> : null}
            {live?.resolve_ask?.asked_at
              ? ` — asked ${new Date(live.resolve_ask.asked_at * 1000).toLocaleTimeString(
                  undefined, { hour: 'numeric', minute: '2-digit' })}`
              : null}. It will fix the branch and post a fresh card.
          </span>
        ) : live?.can_approve ? (
          <button
            type="button"
            disabled={asking}
            onClick={() => void askNeo()}
            className="self-start rounded-pill border border-line px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-ink disabled:opacity-50"
          >
            {asking ? 'Asking…' : 'Ask Neo to resolve'}
          </button>
        ) : null}
        {askErr && <span className="text-2xs text-red">{askErr}</span>}
      </div>
    )
  } else if (status === 'killed') {
    // The run died without a verdict (the engine was killed
    // mid-gate and the card froze on 'approved'). Say so plainly and offer
    // the fresh tap right here.
    footer = (
      <div className="flex min-w-0 flex-col gap-2">
        <span className="flex min-w-0 items-start gap-1.5 text-2xs text-red">
          <Warning size={14} weight="bold" className="mt-0.5 shrink-0" />
          <span className="min-w-0 whitespace-pre-wrap break-words">
            {live?.detail || 'The promotion engine was killed mid-run — it never reached a verdict.'}
          </span>
        </span>
        {live?.can_approve && (
          <div className="flex items-center gap-2">
            <SendButton sending={sending} sent={false} onSend={onSend} label="Approve & ship again" color="blue" />
            <span className="text-2xs text-ink-muted">Nothing shipped — a fresh run starts from the gates.</span>
          </div>
        )}
      </div>
    )
  } else if (SELFMOD_IN_FLIGHT.has(status) || sending) {
    footer = (
      <span className="flex items-center gap-1.5 text-2xs text-ink-soft">
        <ArrowClockwise size={14} weight="bold" className="animate-spin" />
        {live?.shipping_sha && live?.detail
          // An OLDER commit of this branch is shipping; the head moved since
          // that approval. Say so, and offer no tap (the server 409s it).
          ? <>{live.detail}</>
          : status === 'queued'
          ? <>Queued — {live?.detail || 'another promotion is shipping first'}. It goes next, automatically.</>
          : status === 'launched' || status === 'suite_running' || status === 'tests_queued' || status === 'tests_still_queued'
            ? <>{live?.detail || 'Running the gates.'}</>
            : <>Shipping — tests, merge, restart, health check. Neo goes quiet for a few seconds; that&rsquo;s expected.</>}
      </span>
    )
  } else if (live && !live.can_approve) {
    footer = <span className="text-2xs text-ink-muted">Waiting on a super admin to approve.</span>
  } else {
    footer = (
      <div className="flex flex-col gap-2">
        <div className="flex items-center gap-2">
          <SendButton sending={sending} sent={false} onSend={onSend} label="Approve & ship" color="blue" />
          <span className="text-2xs text-ink-muted">Approves this exact commit — a new push needs a fresh yes.</span>
        </div>
        {holdText && (
          <span className="text-2xs text-ink-soft" data-testid="auto-ship-hold">Auto-ship: {holdText}</span>
        )}
        {live?.staging_available && (
          <div className="flex min-w-0 flex-wrap items-center gap-2 text-2xs">
            {occupied ? (
              <>
                <span className="min-w-0 break-words text-amber-700">
                  Staging is running {occupied.branch ? <code className="text-[11px]">{occupied.branch}</code> : 'another branch'}
                  {occupied.requested_by ? ` (${occupied.requested_by}'s)` : ''} — deploying replaces it.
                </span>
                <button
                  type="button"
                  disabled={stagingInFlight}
                  onClick={() => void deployToStaging(true)}
                  className="rounded-pill border border-line px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-ink disabled:opacity-50"
                >
                  {stagingInFlight ? 'Deploying to staging…' : 'Deploy anyway'}
                </button>
                <button
                  type="button"
                  onClick={() => setOccupied(null)}
                  className="rounded-pill px-2 py-1.5 text-2xs font-semibold uppercase tracking-wide text-ink-muted"
                >
                  Cancel
                </button>
              </>
            ) : (
            <button
              type="button"
              disabled={stagingInFlight}
              onClick={() => void deployToStaging()}
              className="rounded-pill border border-line px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-ink disabled:opacity-50"
            >
              {stagingInFlight ? 'Deploying to staging…' : stagedCurrent ? 'Redeploy to staging' : 'Deploy to staging'}
            </button>
            )}
            {stagingInFlight ? (
              <span className="flex items-center gap-1 text-ink-soft">
                <ArrowClockwise size={12} weight="bold" className="animate-spin" /> pushing, restarting, health-checking…
              </span>
            ) : stagingRun?.status === 'staged' ? (
              <span className="text-sage-deep">
                {stagedCurrent ? 'This commit is on staging' : `Older commit on staging (${String(stagingRun.sha ?? '').slice(0, 7)})`}
                {stagingRun.url && <> · <a href={`${stagingRun.url}/app/`} target="_blank" rel="noreferrer" className="underline">open staging</a></>}
              </span>
            ) : stagingRun?.status === 'failed' ? (
              <span className="min-w-0 break-words text-red">staging deploy failed{stagingRun.detail ? ` — ${stagingRun.detail}` : ''}</span>
            ) : (
              <span className="text-ink-muted">try it on staging before shipping</span>
            )}
            {stageErr && <span className="text-red">{stageErr}</span>}
          </div>
        )}
        <div className="flex flex-wrap items-center gap-x-2 text-2xs text-ink-muted">
          {live?.last_commit_at && <span>last touched {touchedStamp(live.last_commit_at)}</span>}
          {(live?.stale_files?.length ?? 0) > 0 && (
            <span className="text-red">{live!.stale_files!.length} file{live!.stale_files!.length === 1 ? '' : 's'} since rewritten on deploy — will conflict</span>
          )}
          {live?.already_landed && <span className="text-sage-deep">already on the deploy branch — nothing left to ship</span>}
          {(live?.new_modules?.length ?? 0) > 0 && <span className="text-red">adds new module{live!.new_modules!.length === 1 ? '' : 's'} — looks like an app, not platform code</span>}
          <button
            type="button"
            disabled={retiring}
            onClick={() => void retireIt()}
            className={clsx('rounded-pill border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide',
              retireArmed ? 'border-red text-red' : 'border-line text-ink-muted')}
          >
            {retiring ? 'Retiring…' : retireArmed ? 'Confirm retire' : 'Retire'}
          </button>
        </div>
      </div>
    )
  }

  // What hands-free voice reads as this card's outcome (lib/voiceAck): only
  // the SERVER's ledger counts — a local tap in flight is not "approved".
  const voiceStatus = sending ? 'pending'
    : status === 'promoted' || status === 'superseded' ? 'done'
      : status === 'refused' || status === 'rolled_back' || status === 'killed' ? 'failed'
        : SELFMOD_IN_FLIGHT.has(status) ? 'accepted' : 'idle'

  return (
    <Shell label={label} accent="sand" footer={footer}>
      <span hidden data-voice-status={voiceStatus}
        data-voice-reason={voiceStatus === 'failed'
          ? (live?.detail || (status === 'rolled_back' ? 'Rolled back, Neo came back unhealthy' : 'The gate refused this branch'))
          : undefined} />
      <div className="flex flex-col gap-2">
        {/* The headline is "what this changes" in plain language. When the
            emitter had none to use it falls back to the branch name, and the
            first commit subject drops into the labelled list below — a
            subject is written for the log, and one headlined as the card read
            to the owner as a privilege request ("why does it want root
            permissions", "disk reaper: let the worktree stage
            actually run as root"). */}
        <p className="text-[14px] font-medium text-ink">
          {cardHeadline(branch, meta?.title as string | undefined, commits,
                        meta?.title_from as string | undefined)}
        </p>
        <div className="flex flex-wrap items-baseline gap-x-2 text-2xs text-ink-muted">
          <BuildLink branch={branch} />
          <span>{count} commit{count === 1 ? '' : 's'}{shaShort && <> · {shaShort}</>}</span>
        </div>
        {commits.length > 0 && (
          <div className="flex flex-col gap-1">
            <p className="text-2xs uppercase tracking-wide text-ink-muted">
              {commits.length === 1 ? 'Commit' : 'Commits'}
            </p>
            <ul className="flex flex-col gap-1">
              {commits.map((c, i) => (
                <li key={i} className="flex items-start gap-1.5 text-[12.5px] text-ink-soft">
                  <span className="mt-[6px] size-1 shrink-0 rounded-full bg-ink-muted/50" />
                  <span className="min-w-0">{c}</span>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </Shell>
  )
}

/* ----- helpers ----- */

function recipientNames(value: unknown): string[] {
  if (value == null) return []
  if (Array.isArray(value)) {
    return value.map(v => {
      if (typeof v === 'string') return v
      if (v && typeof v === 'object') {
        const o = v as Record<string, unknown>
        return String(o.name ?? o.email ?? '')
      }
      return String(v)
    }).filter(Boolean)
  }
  if (typeof value === 'string') return value.split(',').map(s => s.trim()).filter(Boolean)
  if (value && typeof value === 'object') {
    const o = value as Record<string, unknown>
    return [String(o.name ?? o.email ?? '')].filter(Boolean)
  }
  return [String(value)]
}

function Shell({
  label,
  accent,
  children,
  footer,
  flush,
}: {
  label: React.ReactNode
  accent: 'sand' | 'blue' | 'purple' | 'teal'
  children: React.ReactNode
  footer: React.ReactNode
  /** The body draws its own full-width rows — dividers and header strips that
   *  must reach the card border — so Shell leaves it alone. Every other body
   *  gets the gutter by default: the selfmod card once shipped with its title
   *  and branch flush against the border because padding was the caller's job
   *  and this one caller forgot. */
  flush?: boolean
}) {
  const dot = { sand: 'bg-sand', blue: 'text-blue', purple: 'text-purple', teal: 'text-teal' }
  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label="Draft"
        className="ml-12 max-w-[40rem] overflow-hidden rounded-card border border-line bg-paper shadow-soft"
      >
        <header className="flex items-center justify-between border-b border-line px-4 py-2.5">
          <div className="flex items-center gap-2 text-2xs uppercase tracking-wide text-ink-muted">
            {accent === 'sand' ? (
              <span className={clsx('inline-block h-1.5 w-1.5 rounded-pill', dot.sand)} />
            ) : null}
            {label}
          </div>
        </header>
        {flush ? children : <div className="px-4 py-3">{children}</div>}
        <CardFooter>
          {footer}
        </CardFooter>
      </article>
    </div>
  )
}

/** Everybody a mail or an invitation goes to, by whole address. */
function AddressChips({ people }: { people: MailPerson[] }) {
  return <Chips names={people.map(p => p.raw)} />
}

/** Why a card of addresses cannot be sent, or ''. The server refuses it too. */
function unclearIn(...lists: MailPerson[][]): string {
  const bad = lists.flat().filter(p => !p.address).map(p => p.raw)
  return bad.length ? `It is not clear which address this is: ${bad.join(', ')}.` : ''
}

function CannotSend({ why }: { why: string }) {
  return <span className="text-2xs text-red">Can’t send this: {why}</span>
}

function Chips({ names }: { names: string[] }) {
  if (names.length === 0) return <span className="text-ink-muted">…</span>
  return (
    <>
      {names.map((n, i) => (
        <span
          key={`${n}-${i}`}
          className="inline-flex min-w-0 items-center gap-1.5 rounded-pill bg-bubble px-2 py-0.5 text-2xs font-medium text-ink [overflow-wrap:anywhere]"
        >
          {n}
        </span>
      ))}
    </>
  )
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-baseline gap-3 py-2">
      <span className="w-14 shrink-0 text-2xs uppercase tracking-wide text-ink-muted">{label}</span>
      <div className="flex-1 min-w-0 flex flex-wrap items-center gap-1.5">{children}</div>
    </div>
  )
}

function SendButton({
  sending,
  sent,
  onSend,
  label,
  color,
}: {
  sending: boolean
  sent: boolean
  onSend: () => void
  label: string
  color: 'blue' | 'purple'
}) {
  if (sent) {
    return (
      <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill bg-green-soft px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-green-deep">
        <CheckCircle size={14} weight="fill" />
        Sent
      </span>
    )
  }
  return (
    <button
      type="button"
      onClick={onSend}
      disabled={sending}
      className={clsx(
        'inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-white',
        'transition-colors duration-[var(--duration-base)] ease-humanist',
        'focus:outline-none focus-visible:ring-2 focus-visible:ring-offset-2 focus-visible:ring-offset-paper',
        color === 'blue' ? 'bg-blue focus-visible:ring-blue' : 'bg-purple focus-visible:ring-purple',
        sending ? 'opacity-60 cursor-wait' : 'hover:brightness-110',
      )}
    >
      <PaperPlaneTilt size={14} weight="fill" />
      {sending ? 'Sending…' : label}
    </button>
  )
}

/* ----- email ----- */
function EmailDraftCard({ meta, sending, sent, onSend }: CardProps) {
  const to = mailPeople(meta?.to)
  const cc = mailPeople(meta?.cc)
  const bcc = mailPeople(meta?.bcc)
  const problem = sent ? '' : unclearIn(to, cc, bcc)
  const subject = typeof meta?.subject === 'string' ? meta.subject : ''
  const body = typeof meta?.body === 'string' ? meta.body : ''
  return (
    <Shell label="Email draft" accent="sand" flush footer={problem ? <CannotSend why={problem} /> : <SendButton sending={sending} sent={sent} onSend={onSend} label="Send" color="blue" />}>
      <div className="divide-y divide-line px-4 text-[14px]">
        <Row label="To"><AddressChips people={to} /></Row>
        {cc.length > 0 && <Row label="Cc"><AddressChips people={cc} /></Row>}
        {bcc.length > 0 && <Row label="Bcc"><AddressChips people={bcc} /></Row>}
        {subject && (
          <Row label="Subject">
            <span className="text-ink">{subject}</span>
          </Row>
        )}
      </div>
      {body && (
        <div className="px-4 py-3">
          <p className="whitespace-pre-wrap font-serif text-[15px] leading-[1.55] text-ink">{body}</p>
        </div>
      )}
    </Shell>
  )
}

/* ----- slack ----- */
/** The destination as the server resolved it (slack_target.label_for):
 *  "Sam Member" for a user id, "qa" for a channel id, the people of a group
 *  DM — never a raw U…/C… id. Falls back to the stored value. */
type SlackTarget = { label: string; kind: 'user' | 'channel' | 'group_dm' | 'unknown'; raw: string }
function slackTargetOf(meta: DraftMeta | undefined): SlackTarget | null {
  const t = meta?._target as Partial<SlackTarget> | undefined
  if (t && typeof t.label === 'string' && t.label) {
    return { label: t.label, kind: (t.kind as SlackTarget['kind']) || 'unknown', raw: String(t.raw ?? '') }
  }
  const channel = typeof meta?.channel === 'string' ? meta.channel : ''
  if (channel) return { label: channel.replace(/^#/, ''), kind: channel.startsWith('#') ? 'channel' : 'unknown', raw: channel }
  const to = recipientNames(meta?.to)
  return to[0] ? { label: to[0], kind: 'user', raw: to[0] } : null
}

type SlackPick =
  | { kind: 'person'; label: string; email: string; source: string }
  | { kind: 'channel'; label: string; id: string; isPrivate: boolean }
  | { kind: 'group_dm'; label: string; id: string }

/** One search box over BOTH directories Neo already has — people (the
 *  federated /api/contacts: org, Microsoft, Slack, Google) and the Slack
 *  conversations Neo can post to (/api/slack/channels). The same lists
 *  the participants row and the Teams card use; nothing Slack-only. */
function SlackDestinationPicker({ onPick, onClose }: { onPick: (p: SlackPick) => void; onClose: () => void }) {
  const [q, setQ] = useState('')
  const [people, setPeople] = useState<Contact[]>([])
  const [convos, setConvos] = useState<SlackChannelOption[] | null>(null)
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    const ac = new AbortController()
    listSlackChannels(ac.signal).then(r => setConvos(r.channels)).catch(() => setConvos([]))
    return () => ac.abort()
  }, [])
  useEffect(() => {
    if (q.trim().length < 2) { setPeople([]); return }
    const ac = new AbortController()
    const t = window.setTimeout(() => {
      setBusy(true)
      searchContacts(q.trim(), ac.signal)
        .then(r => setPeople(r.contacts))
        .catch(() => { /* a superseded keystroke */ })
        .finally(() => setBusy(false))
    }, 200)
    return () => { window.clearTimeout(t); ac.abort() }
  }, [q])
  const needle = q.trim().toLowerCase()
  const matchedConvos = (convos ?? []).filter(c => !needle || c.name.toLowerCase().includes(needle)).slice(0, 6)
  return (
    <div className="border-b border-line px-4 py-2">
      <div className="flex items-center gap-2">
        <input
          autoFocus
          value={q}
          onChange={e => setQ(e.target.value)}
          onKeyDown={e => { if (e.key === 'Escape') onClose() }}
          placeholder="Person or #channel…"
          aria-label="Search people and Slack channels"
          className="min-w-0 flex-1 rounded-lg border border-line bg-canvas px-2.5 py-1.5 text-[13px] text-ink"
        />
        <button type="button" onClick={onClose} className="text-2xs text-ink-muted hover:text-ink">Cancel</button>
      </div>
      <div className="mt-2 max-h-56 overflow-y-auto">
        {matchedConvos.map(c => (
          <button
            key={c.id}
            type="button"
            onClick={() => onPick(c.kind === 'group_dm'
              ? { kind: 'group_dm', label: c.name, id: c.id }
              : { kind: 'channel', label: c.name, id: c.id, isPrivate: c.is_private })}
            className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-[13px] text-ink hover:bg-bubble"
          >
            {c.kind === 'group_dm' ? <At size={11} weight="bold" className="text-ink-muted" /> : <Hash size={12} weight="bold" className="text-purple" />}
            <span className="min-w-0 flex-1 truncate">{c.name}</span>
            {c.is_private && <span className="text-2xs text-ink-muted">private</span>}
          </button>
        ))}
        {people.map(p => (
          <button
            key={p.email}
            type="button"
            onClick={() => onPick({ kind: 'person', label: p.name || p.email, email: p.email, source: p.source })}
            className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-[13px] text-ink hover:bg-bubble"
          >
            <At size={11} weight="bold" className="text-ink-muted" />
            <span className="min-w-0 flex-1 truncate">{p.name || p.email}</span>
            <span className="truncate text-2xs text-ink-muted">{p.email}</span>
          </button>
        ))}
        {needle.length >= 2 && !busy && people.length === 0 && matchedConvos.length === 0 && (
          <p className="px-2 py-1.5 text-2xs text-ink-muted">No one and no channel matches.</p>
        )}
        {convos === null && <p className="px-2 py-1.5 text-2xs text-ink-muted">Loading channels…</p>}
      </div>
    </div>
  )
}

function SlackDraftCard({ meta, sending, sent, onSend, taskNumber, draftId }: CardProps) {
  const body = typeof meta?.body === 'string' ? meta.body : ''
  const [picking, setPicking] = useState(false)
  const [local, setLocal] = useState<SlackTarget | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const target = local ?? slackTargetOf(meta)
  const canEdit = Boolean(taskNumber != null && draftId) && !sent && !sending
  const pick = async (p: SlackPick) => {
    if (taskNumber == null || !draftId) return
    setPicking(false)
    setErr(null)
    const patch: DraftPatch = p.kind === 'person' ? { to: p.email } : { channel: p.kind === 'channel' ? `#${p.label}` : p.id }
    const optimistic: SlackTarget = p.kind === 'person'
      ? { label: p.label, kind: 'user', raw: p.email }
      : { label: p.label, kind: p.kind, raw: p.kind === 'channel' ? `#${p.label}` : p.id }
    setLocal(optimistic)
    try {
      await updateDraft(taskNumber, draftId, patch)
      window.dispatchEvent(new CustomEvent('echo-thread-reload')) // Send returns the served card
    } catch (e) {
      setLocal(null)
      setErr(e instanceof Error ? e.message : 'Could not change the recipient')
    }
  }
  const isChannel = target?.kind === 'channel'
  return (
    <Shell
      label={<><span className="font-mono text-[14px] text-purple">#</span>Slack message</>}
      accent="purple"
      flush
      footer={<SendButton sending={sending} sent={sent} onSend={onSend} label="Send" color="purple" />}
    >
      <div className="flex items-center gap-2 border-b border-line px-4 py-2 text-[14px]">
        <span className="text-2xs uppercase tracking-wide text-ink-muted">To</span>
        {target ? (
          <span
            className={clsx(
              'inline-flex items-center gap-1.5 rounded-pill px-2 py-0.5',
              isChannel ? 'bg-purple-soft text-purple-deep' : 'bg-bubble text-ink',
            )}
            title={target.raw !== target.label ? target.raw : undefined}
          >
            {isChannel ? <Hash size={12} weight="bold" /> : <At size={11} weight="bold" className="text-ink-muted" />}
            <span className="font-medium">{target.label}</span>
          </span>
        ) : (
          <span className="text-ink-muted">…</span>
        )}
        {canEdit && !picking && (
          <button type="button" onClick={() => setPicking(true)} className="ml-auto text-2xs text-ink-muted hover:text-ink">
            Change
          </button>
        )}
      </div>
      {picking && <SlackDestinationPicker onPick={pick} onClose={() => setPicking(false)} />}
      {err && <p className="px-4 pt-2 text-2xs text-danger">{err}</p>}
      {body && (
        <div className="px-4 py-3">
          <p className="whitespace-pre-wrap text-[15px] leading-[1.55] text-ink">{body}</p>
        </div>
      )}
    </Shell>
  )
}

/** What a yes acts on, next to the name it goes by. */
function RealId({ id, name }: { id: string; name: string }) {
  return id && id !== name ? <span className="ml-2 break-all text-2xs text-ink-muted">{id}</span> : null
}

/* ----- share (owner approves giving someone access to an app or device) ----- */
// A formal share card for the sharer to approve. The server
// (neo/domain/share_cards.py) executes the grant only when the resource's OWNER
// taps; anyone else's tap comes back as a refusal naming the owner.
function ShareDraftCard({ meta, sending, sent, onSend }: CardProps) {
  // The same fields, in the same order, as the server acts on (share_cards.py).
  const resource = String(meta?.resource || meta?.kind || '').trim().toLowerCase() === 'device' ? 'device' : 'app'
  const id = String(meta?.id || meta?.slug || meta?.device_id || '').trim()
  const name = String(meta?.label || id)
  const grantee = String(meta?.grantee || meta?.email || '').trim()
  const reason = typeof meta?.reason === 'string' ? meta.reason : ''
  const btn = sent ? (
    <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill bg-green-soft px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-green-deep">
      <CheckCircle size={14} weight="fill" />
      Shared
    </span>
  ) : (
    <button
      type="button"
      onClick={onSend}
      disabled={sending}
      className={clsx(
        'inline-flex items-center gap-1.5 rounded-pill bg-ink px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-paper',
        'transition-colors duration-[var(--duration-base)] ease-humanist',
        'focus:outline-none focus-visible:ring-2 focus-visible:ring-ink focus-visible:ring-offset-2 focus-visible:ring-offset-paper',
        sending ? 'opacity-60 cursor-wait' : 'hover:brightness-110',
      )}
    >
      {sending ? 'Sharing…' : 'Approve share'}
    </button>
  )
  return (
    <Shell label={<>Share {resource}</>} accent="teal" flush footer={btn}>
      <div className="divide-y divide-line px-4 text-[14px]">
        <Row label={resource === 'device' ? 'Device' : 'App'}>
          <Chips names={[name]} />
          <RealId id={id} name={name} />
        </Row>
        <Row label="With"><Chips names={grantee ? [grantee] : []} /></Row>
      </div>
      <div className="px-4 py-3">
        <p className="text-[13px] leading-[1.5] text-ink-muted">
          {reason ? `${reason} ` : ''}
          {resource === 'device'
            ? 'They can use this machine\'s browser through Neo. Terminal and commands stay with you. Only the owner can approve.'
            : 'They can open and run this app. You stay the owner. Only the owner can approve.'}
        </p>
      </div>
    </Shell>
  )
}

/* ----- access_request (another person's agent asks YOU) ----- */
// The card sits in the recipient's own "Access requests"
// thread. It may carry several items (app, device, app co-ownership, thread,
// vault entry, or a free-form decision). Approve runs each item's grant and
// wakes the requesting task; an optional reply is relayed into that wake.
// neo/domain/access_requests.py re-checks that the tapper is who it's for.
type AccessItem = { resource: string; id: string; label: string; question?: string; title?: string }
const ACCESS_KIND_LABEL: Record<string, string> = {
  app: 'App', device: 'Device', app_owner: 'Co-own app', thread: 'Thread',
  vault: 'Vault entry', decision: 'Decision', connection: 'Shared sign-in',
}
function AccessRequestDraftCard({ meta, sent }: CardProps) {
  const requestId = String(meta?.request_id ?? '')
  const rawItems: unknown[] = Array.isArray(meta?.items) ? meta.items : []
  const items: AccessItem[] = rawItems.length
    ? rawItems.map((x) => {
      const o = (x ?? {}) as Record<string, unknown>
      return { resource: String(o.resource ?? ''), id: String(o.id ?? ''), label: String(o.label ?? o.id ?? ''),
        question: typeof o.question === 'string' ? o.question : undefined,
        title: typeof o.title === 'string' ? o.title : undefined }
    })
    : [{ resource: String(meta?.resource ?? 'app'), id: String(meta?.id ?? ''), label: String(meta?.label ?? meta?.id ?? '') }]
  const requester = String(meta?.requester ?? '')
  const reason = typeof meta?.reason === 'string' ? meta.reason : ''
  const taskNo = meta?.task_number ? String(meta.task_number) : ''
  const runCapable = meta?.run_capable != null ? !!meta.run_capable
    : items.some((i) => i.resource === 'app' || i.resource === 'device')
  const onlyDecision = items.length === 1 && items[0].resource === 'decision'
  const onlyConnection = items.length > 0 && items.every((i) => i.resource === 'connection')
  const asked = String(meta?.scope ?? 'run') === 'standing' ? 'standing' : 'run'
  const hrs = Math.max(1, Math.round(Number(meta?.run_grant_secs ?? 7200) / 3600))
  const initial = typeof meta?.decision === 'string' ? meta.decision : (sent ? 'approved' : '')
  const [decision, setDecision] = useState<string>(initial)
  const [itemStatus, setItemStatus] = useState<string[]>(Array.isArray(meta?.item_status) ? meta.item_status.map(String) : [])
  const [picked, setPicked] = useState<boolean[]>(() => items.map(() => true))
  const [reply, setReply] = useState<string>(typeof meta?.reply === 'string' ? meta.reply : '')
  const [busy, setBusy] = useState<string>('')
  const [error, setError] = useState<string>('')

  const act = async (d: 'approve' | 'deny', scope?: 'run' | 'standing') => {
    if (!requestId || busy) return
    setBusy(d + (scope ?? '')); setError('')
    const subset = items.length > 1 && picked.some((p) => !p)
      ? picked.map((p, i) => (p ? i : -1)).filter((i) => i >= 0) : undefined
    try {
      const r = await decideAccessRequest(requestId, d, scope, { reply: reply.trim() || undefined, items: d === 'approve' ? subset : undefined })
      if (r?.ok) {
        setDecision(r.status ?? (d === 'approve' ? 'approved' : 'denied'))
        if (Array.isArray(r.item_status)) setItemStatus(r.item_status)
      } else setError(r?.detail || r?.error || 'That did not go through.')
    } catch (e) {
      setError(e instanceof Error ? e.message : 'That did not go through.')
    } finally {
      setBusy('')
    }
  }
  const pill = (cls: string) => clsx(
    'inline-flex items-center gap-1.5 rounded-pill px-3 py-1.5 text-2xs font-medium uppercase tracking-wide',
    'transition-colors duration-[var(--duration-base)] ease-humanist',
    'focus:outline-none focus-visible:ring-2 focus-visible:ring-ink focus-visible:ring-offset-2 focus-visible:ring-offset-paper',
    busy ? 'opacity-60 cursor-wait' : 'hover:brightness-110', cls)
  const nonePicked = items.length > 1 && !picked.some(Boolean)
  const footer = decision ? (
    <span className={clsx('inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill px-3 py-1.5 text-2xs font-medium uppercase tracking-wide',
      decision === 'approved' ? 'bg-green-soft text-green-deep' : 'bg-line text-ink-muted')}>
      {decision === 'approved' ? <CheckCircle size={14} weight="fill" /> : <XCircle size={14} weight="fill" />}
      {decision === 'approved' ? 'Approved' : (onlyDecision ? 'Declined' : 'Denied')}
    </span>
  ) : (
    <div className="flex flex-wrap items-center justify-end gap-2">
      <button type="button" disabled={!!busy} onClick={() => act('deny')}
        className={pill('border border-line bg-paper text-ink')}>
        {busy === 'deny' ? 'Denying…' : (onlyDecision ? 'Decline' : 'Deny')}
      </button>
      {runCapable ? (
        <>
          <button type="button" disabled={!!busy || nonePicked} onClick={() => act('approve', 'standing')}
            className={pill(asked === 'standing' ? 'bg-ink text-paper' : 'border border-line bg-paper text-ink')}>
            {busy === 'approvestanding' ? 'Sharing…' : 'Always'}
          </button>
          <button type="button" disabled={!!busy || nonePicked} onClick={() => act('approve', 'run')}
            className={pill(asked === 'run' ? 'bg-ink text-paper' : 'border border-line bg-paper text-ink')}>
            {busy === 'approverun' ? 'Approving…' : 'This run only'}
          </button>
        </>
      ) : (
        <button type="button" disabled={!!busy || nonePicked} onClick={() => act('approve', 'standing')}
          className={pill('bg-ink text-paper')}>
          {busy === 'approvestanding' ? 'Approving…' : (items.length > 1 && picked.some((p) => !p) ? 'Approve selected' : 'Approve')}
        </button>
      )}
    </div>
  )
  return (
    <Shell label={<>{onlyDecision ? 'Decision needed' : 'Access request'}</>} accent="teal" flush footer={footer}>
      <div className="divide-y divide-line px-4 text-[14px]">
        <Row label="From"><Chips names={requester ? [requester] : []} /></Row>
        {items.map((it, i) => (
          <Row key={`${it.resource}:${it.id}`} label={ACCESS_KIND_LABEL[it.resource] ?? 'Item'}>
            <span className="flex items-start gap-2 text-ink">
              {items.length > 1 && !decision ? (
                <input type="checkbox" className="mt-1" checked={picked[i]} disabled={!!busy}
                  aria-label={`Approve ${it.label}`}
                  onChange={(e) => setPicked((p) => p.map((v, j) => (j === i ? e.target.checked : v)))} />
              ) : null}
              <span>
                {it.resource === 'decision' ? (it.question || it.label) : it.label}
                {it.title ? <span className="text-ink-muted"> · {it.title}</span> : null}
                {it.resource === 'decision' ? null : <RealId id={it.id} name={it.label} />}
                {itemStatus[i] && items.length > 1
                  ? <span className="ml-2 text-2xs uppercase text-ink-muted">{itemStatus[i]}</span> : null}
              </span>
            </span>
          </Row>
        ))}
        {taskNo ? <Row label="Task"><span className="text-ink">#{taskNo}</span></Row> : null}
      </div>
      <div className="px-4 py-3">
        <p className="text-[13px] leading-[1.5] text-ink-muted">
          {reason && !onlyDecision ? `${reason} ` : ''}
          {runCapable ? `"This run only" lasts about ${hrs}h and is then revoked for apps and devices; "Always" is a standing share you can revoke later. ` : ''}
          {onlyDecision ? 'Nothing is shared either way; your answer (and any reply) goes back to their task.'
            : onlyConnection ? 'Approve lets this one person use your shared sign-in until you take it back on the Integrations page. They never see the password or key.'
            : 'Nothing changes ownership unless co-ownership is asked for. Vault entries are shared for use, never shown.'}
        </p>
        {decision ? (reply ? <p className="mt-2 text-[13px] text-ink">Reply: {reply}</p> : null) : (
          <textarea value={reply} onChange={(e) => setReply(e.target.value)} disabled={!!busy}
            rows={2} maxLength={2000} placeholder="Optional reply to them"
            className="mt-2 w-full rounded-md border border-line bg-paper px-2 py-1.5 text-[13px] text-ink" />
        )}
        {error ? <p className="mt-2 text-[13px] text-red">{error}</p> : null}
      </div>
    </Shell>
  )
}

/* ----- social_delete (LinkedIn / X live-post removal via browser session) ----- */
function SocialDeleteDraftCard({ meta, sending, sent, onSend }: CardProps) {
  const rawPlatform = String(meta?.platform ?? '').toLowerCase()
  const platform = rawPlatform === 'twitter' ? 'x' : rawPlatform
  const platformLabel = platform === 'linkedin' ? 'LinkedIn' : platform === 'x' ? 'X (Twitter)' : (rawPlatform || 'social')
  const url = typeof meta?.post_url === 'string' ? meta.post_url : (typeof meta?.url === 'string' ? meta.url : '')
  const note = typeof meta?.note === 'string' ? meta.note : ''

  const deleteBtn = sent ? (
    <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill bg-green-soft px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-green-deep">
      <CheckCircle size={14} weight="fill" />
      Deleted
    </span>
  ) : (
    <button
      type="button"
      onClick={onSend}
      disabled={sending}
      className={clsx(
        'inline-flex items-center gap-1.5 rounded-pill bg-red-600 px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-white',
        'transition-colors duration-[var(--duration-base)] ease-humanist',
        'focus:outline-none focus-visible:ring-2 focus-visible:ring-red-600 focus-visible:ring-offset-2 focus-visible:ring-offset-paper',
        sending ? 'opacity-60 cursor-wait' : 'hover:brightness-110',
      )}
    >
      {sending ? 'Deleting…' : 'Delete post'}
    </button>
  )

  return (
    <Shell
      label={<>Delete {platformLabel} post</>}
      accent="teal"
      flush
      footer={deleteBtn}
    >
      <div className="divide-y divide-line px-4 text-[14px]">
        <Row label="Where"><Chips names={[platformLabel]} /></Row>
        {url && (
          <Row label="Post">
            <a
              href={url}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 text-blue hover:underline break-all"
            >
              {url}
              <ArrowSquareOut size={12} weight="bold" className="shrink-0" />
            </a>
          </Row>
        )}
      </div>
      <div className="px-4 py-3">
        <p className="text-[13px] leading-[1.5] text-ink-muted">
          {note || 'Removes this live post from the network via the connected browser session. This is outward and effectively irreversible.'}
        </p>
      </div>
    </Shell>
  )
}

/* ----- buffer (read-only fallback) ----- */
function BufferDraftCard({ meta, sending, sent, onSend }: CardProps) {
  const channels = recipientNames(meta?.channels)
  const body = typeof meta?.body === 'string' ? meta.body : ''
  return (
    <Shell
      label={<><span className="inline-block h-1.5 w-1.5 rounded-pill bg-teal" />Buffer post</>}
      accent="teal"
      flush
      footer={
        sent ? (
          <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill bg-green-soft px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-green-deep">
            <CheckCircle size={14} weight="fill" /> Published
          </span>
        ) : (
          <button
            type="button"
            onClick={onSend}
            disabled={sending}
            className={clsx(
              'inline-flex items-center gap-1.5 rounded-pill bg-teal px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-on-teal transition-colors',
              sending ? 'cursor-wait opacity-60' : 'hover:brightness-110',
            )}
          >
            <PaperPlaneTilt size={14} weight="fill" />
            {sending ? 'Publishing…' : 'Publish'}
          </button>
        )
      }
    >
      <div className="flex items-center gap-2 border-b border-line px-4 py-2 text-[14px]">
        <span className="text-2xs uppercase tracking-wide text-ink-muted">To</span>
        <div className="flex flex-wrap items-center gap-1.5"><Chips names={channels} /></div>
      </div>
      {body && (
        <div className="px-4 py-3">
          <p className="whitespace-pre-wrap text-[15px] leading-[1.55] text-ink">{body}</p>
        </div>
      )}
    </Shell>
  )
}

/* ----- youtube (video upload) ----- */
function YouTubeDraftCard({ meta, sending, sent, onSend }: CardProps) {
  const title = typeof meta?.title === 'string' ? meta.title : ''
  const description =
    typeof meta?.description === 'string'
      ? meta.description
      : typeof meta?.body === 'string'
        ? meta.body
        : ''
  const video = typeof meta?.video === 'string' ? meta.video : ''
  const privacy = (typeof meta?.privacy === 'string' ? meta.privacy : 'public').toLowerCase()
  const url = typeof meta?.youtube_url === 'string' ? meta.youtube_url : ''
  return (
    <Shell
      label={<><span className="inline-block h-1.5 w-1.5 rounded-pill bg-red" />YouTube upload</>}
      accent="teal"
      flush
      footer={
        sent ? (
          <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill bg-green-soft px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-green-deep">
            <CheckCircle size={14} weight="fill" /> Published
          </span>
        ) : (
          <button
            type="button"
            onClick={onSend}
            disabled={sending}
            className={clsx(
              'inline-flex items-center gap-1.5 rounded-pill bg-teal px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-on-teal transition-colors',
              sending ? 'cursor-wait opacity-60' : 'hover:brightness-110',
            )}
          >
            <PaperPlaneTilt size={14} weight="fill" />
            {sending ? 'Uploading…' : 'Publish'}
          </button>
        )
      }
    >
      <div className="flex items-center gap-2 border-b border-line px-4 py-2 text-[14px]">
        <VideoCamera size={16} className="text-ink-muted" />
        <span className="truncate text-ink">{video || 'video'}</span>
        <span className="ml-auto text-2xs uppercase tracking-wide text-ink-muted">{privacy}</span>
      </div>
      {title && (
        <div className="px-4 pt-3">
          <p className="text-[15px] font-semibold leading-snug text-ink">{title}</p>
        </div>
      )}
      {description && (
        <div className="px-4 py-3">
          <p className="whitespace-pre-wrap text-[15px] leading-[1.55] text-ink">{description}</p>
        </div>
      )}
      {sent && url && (
        <div className="px-4 pb-3 pt-1">
          <a
            href={url}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1.5 rounded-pill bg-red/10 px-3 py-1.5 text-[13px] font-medium text-red transition-colors hover:bg-red/20"
          >
            <ArrowSquareOut size={15} weight="bold" />
            Watch on YouTube
          </a>
        </div>
      )}
    </Shell>
  )
}

/* ----- cart (a shopping cart staged at a merchant, waiting on checkout) ----- */

type CartLine = { id: string; title: string; price: string; qty: number; url: string; image: string }

function cartLines(meta: DraftMeta | undefined): CartLine[] {
  const raw = (meta as { items?: unknown } | undefined)?.items
  if (!Array.isArray(raw)) return []
  return raw.flatMap(it => {
    if (!it || typeof it !== 'object') return []
    const o = it as Record<string, unknown>
    const title = typeof o.title === 'string' ? o.title : typeof o.name === 'string' ? o.name : ''
    if (!title) return []
    const qty = typeof o.qty === 'number' ? o.qty : Number(o.qty) || 1
    const image = typeof o.image === 'string' ? o.image : ''
    return [{
      id: typeof o.id === 'string' && o.id ? o.id : typeof o.asin === 'string' && o.asin ? o.asin : title,
      title,
      price: typeof o.price === 'string' ? o.price : '',
      qty: qty > 0 ? qty : 1,
      url: typeof o.url === 'string' ? o.url : '',
      // The app CSP only allows same-origin and data: images, so an external
      // product-photo URL would render as a broken box — treat it as absent
      // and show the placeholder tile instead. Neo saves thumbnails into the
      // task's attachments and points image at /api/tasks/{n}/attachments/…
      image: image.startsWith('/') || image.startsWith('data:') ? image : '',
    }]
  })
}

function cartStr(meta: DraftMeta | undefined, key: string): string {
  const v = (meta as Record<string, unknown> | undefined)?.[key]
  return typeof v === 'string' ? v : ''
}

/** A cart someone else's site is holding for the user, rendered as line items
 *  so the thread shows WHAT is being bought before anything is bought.
 *
 *  Two deliberately different affordances, because they are two different
 *  acts:
 *    * "Check out" is a plain link to the merchant. It opens on whatever
 *      device the user is holding, phone included, and Neo is not in the loop.
 *    * Send ("Open on my Mac", or "my computer" off a Mac) drives the paired desktop bridge to put the
 *      checkout page on the user's own Chrome, where they are already signed
 *      in. Some merchants refuse server IPs, so that browser is the path
 *      that works.
 *  Neither one places the order. Neo carts; the human checks out.
 *
 *  Qty +/- and remove don't mutate anything locally — the real cart lives in
 *  the merchant's session on the user's own browser, which only a Neo turn
 *  can reach. Each tap posts a structured message into the thread (the same
 *  POST the composer makes) and Neo does the walk, then re-emits the card.
 *  status:"ordered" renders the card as a receipt: controls and Send gone.
 *  status:"cancelled" is the same settled treatment with a grey pill — an
 *  order the merchant (or the human) killed after placing. Either way the
 *  card is history, not a control surface; a changed live cart gets a fresh
 *  re-emitted card rather than mutating a settled one. */
function CartDraftCard({ meta, sending, sent, onSend, taskNumber }: CardProps) {
  const merchant = typeof meta?.merchant === 'string' && meta.merchant ? meta.merchant : 'Cart'
  const checkoutUrl = typeof meta?.checkout_url === 'string' ? meta.checkout_url : ''
  const items = cartLines(meta)
  const note = cartStr(meta, 'note')
  const cartStatus = cartStr(meta, 'status').toLowerCase()
  const ordered = cartStatus === 'ordered'
  const cancelled = cartStatus === 'cancelled' || cartStatus === 'canceled'
  const settled = ordered || cancelled
  // Opens on the paired computer, which may not be a Mac or the device in hand.
  const computer = detectPlatform() === 'mac' ? 'Mac' : 'computer'
  const summaryRows: Array<[string, string, boolean]> = [
    ['Subtotal', cartStr(meta, 'subtotal'), false],
    ['Shipping', cartStr(meta, 'shipping'), false],
    ['Tax', cartStr(meta, 'tax'), false],
    ['Total', cartStr(meta, 'total'), true],
  ]
  const detailRows: Array<[string, string]> = [
    ['Ship to', cartStr(meta, 'ship_to')],
    ['Payment', cartStr(meta, 'payment')],
    ['Billing', cartStr(meta, 'billing')],
    ['Arrives', cartStr(meta, 'arrives')],
  ]
  const [actingOn, setActingOn] = useState<string | null>(null)
  const [askedNote, setAskedNote] = useState('')
  const canAct = !settled && !!taskNumber
  const ask = async (line: CartLine, body: string) => {
    if (!taskNumber || actingOn) return
    setActingOn(line.id)
    try {
      await postMessage(taskNumber, body)
      setAskedNote('Asked Neo to update the cart — a fresh card follows in the thread.')
      window.dispatchEvent(new CustomEvent('echo-thread-reload'))
    } catch (e) {
      setAskedNote(e instanceof Error ? e.message : 'Could not reach Neo — try again.')
    } finally {
      setActingOn(null)
    }
  }
  const setQty = (line: CartLine, qty: number) =>
    ask(line, `Cart card: set "${line.title}" to quantity ${qty} in the ${merchant} cart, then re-emit the updated cart card.`)
  const removeLine = (line: CartLine) =>
    ask(line, `Cart card: remove "${line.title}" from the ${merchant} cart, then re-emit the updated cart card.`)
  return (
    <Shell
      label={<><ShoppingCart size={14} weight="fill" className="text-ink-muted" />{merchant} cart</>}
      accent="teal"
      flush
      footer={
        <>
          {checkoutUrl && !settled && (
            <a
              href={checkoutUrl}
              target="_blank"
              rel="noreferrer"
              className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill bg-teal px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-on-teal transition-colors hover:brightness-110"
            >
              <ArrowSquareOut size={14} weight="bold" />
              Check out
            </a>
          )}
          {ordered ? (
            <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill bg-green-soft px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-green-deep">
              <CheckCircle size={14} weight="fill" /> Order placed
            </span>
          ) : cancelled ? (
            <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill bg-canvas px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink-muted">
              <XCircle size={14} weight="fill" /> Order cancelled
            </span>
          ) : sent ? (
            <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill bg-green-soft px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-green-deep">
              <CheckCircle size={14} weight="fill" /> On your {computer}
            </span>
          ) : (
            <button
              type="button"
              onClick={onSend}
              disabled={sending}
              className={clsx(
                'inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill border border-line bg-paper px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink transition-colors',
                sending ? 'cursor-wait opacity-60' : 'hover:bg-bubble',
              )}
            >
              {sending ? 'Opening…' : `Open on my ${computer}`}
            </button>
          )}
        </>
      }
    >
      {items.length === 0 ? (
        <div className="px-4 py-3">
          <p className="text-[15px] text-ink-muted">This cart is empty.</p>
        </div>
      ) : (
        <ul className="divide-y divide-line">
          {items.map((it, i) => (
            <li key={`${it.id}-${i}`} className="flex items-center gap-3 px-4 py-2.5">
              {it.url ? (
                <a href={it.url} target="_blank" rel="noreferrer" className="shrink-0" aria-label={`Open ${it.title} at ${merchant}`}>
                  {it.image ? (
                    <img src={it.image} alt="" className="h-12 w-12 rounded-lg border border-line bg-white object-contain" loading="lazy" />
                  ) : (
                    <span className="flex h-12 w-12 items-center justify-center rounded-lg border border-line bg-canvas/60 text-ink-muted">
                      <ShoppingCart size={18} />
                    </span>
                  )}
                </a>
              ) : it.image ? (
                <img src={it.image} alt="" className="h-12 w-12 shrink-0 rounded-lg border border-line bg-white object-contain" loading="lazy" />
              ) : (
                <span className="flex h-12 w-12 shrink-0 items-center justify-center rounded-lg border border-line bg-canvas/60 text-ink-muted">
                  <ShoppingCart size={18} />
                </span>
              )}
              <span className="min-w-0 flex-1 text-[15px] leading-snug text-ink">
                {it.url ? (
                  <a href={it.url} target="_blank" rel="noreferrer" className="text-ink underline decoration-line underline-offset-2 hover:decoration-ink">
                    {it.title}
                  </a>
                ) : it.title}
                {settled && it.qty > 1 && <span className="ml-1.5 text-2xs text-ink-muted">x{it.qty}</span>}
              </span>
              {canAct && (
                <span className="flex shrink-0 items-center gap-1" aria-label={`Quantity controls for ${it.title}`}>
                  <button
                    type="button"
                    onClick={() => (it.qty <= 1 ? removeLine(it) : setQty(it, it.qty - 1))}
                    disabled={!!actingOn}
                    title={it.qty <= 1 ? 'Remove from cart' : 'One fewer'}
                    className="flex h-6 w-6 items-center justify-center rounded-md border border-line text-ink-muted transition-colors hover:bg-bubble disabled:opacity-40"
                  >
                    <Minus size={12} weight="bold" />
                  </button>
                  <span className={clsx('w-5 text-center text-[13px] tabular-nums', actingOn === it.id ? 'text-ink-muted' : 'text-ink')}>
                    {actingOn === it.id ? '…' : it.qty}
                  </span>
                  <button
                    type="button"
                    onClick={() => setQty(it, it.qty + 1)}
                    disabled={!!actingOn}
                    title="One more"
                    className="flex h-6 w-6 items-center justify-center rounded-md border border-line text-ink-muted transition-colors hover:bg-bubble disabled:opacity-40"
                  >
                    <Plus size={12} weight="bold" />
                  </button>
                  <button
                    type="button"
                    onClick={() => removeLine(it)}
                    disabled={!!actingOn}
                    title="Remove from cart"
                    className="ml-1 flex h-6 w-6 items-center justify-center rounded-md border border-line text-ink-muted transition-colors hover:bg-red-soft hover:text-red-deep disabled:opacity-40"
                  >
                    <Trash size={12} />
                  </button>
                </span>
              )}
              {it.price && <span className="shrink-0 text-[15px] tabular-nums text-ink">{it.price}</span>}
            </li>
          ))}
        </ul>
      )}
      {summaryRows.some(([, v]) => v) && (
        <div className="space-y-1 border-t border-line bg-canvas/40 px-4 py-2.5">
          {summaryRows.map(([label, value, strong]) =>
            value ? (
              <div key={label} className="flex items-baseline gap-3">
                <span className="min-w-0 flex-1 text-2xs uppercase tracking-wide text-ink-muted">{label}</span>
                <span className={clsx('shrink-0 text-[15px] tabular-nums text-ink', strong && 'font-semibold')}>{value}</span>
              </div>
            ) : null,
          )}
        </div>
      )}
      {detailRows.some(([, v]) => v) && (
        <div className="space-y-1 border-t border-line px-4 py-2.5">
          {detailRows.map(([label, value]) =>
            value ? (
              <div key={label} className="flex items-baseline gap-3">
                <span className="w-16 shrink-0 text-2xs uppercase tracking-wide text-ink-muted">{label}</span>
                <span className="min-w-0 flex-1 text-[13px] leading-[1.5] text-ink">{value}</span>
              </div>
            ) : null,
          )}
        </div>
      )}
      {(askedNote || note) && (
        <div className="border-t border-line px-4 py-2.5">
          {askedNote && <p className="text-[13px] leading-[1.5] text-teal-deep">{askedNote}</p>}
          {note && <p className="text-[13px] leading-[1.5] text-ink-muted">{note}</p>}
        </div>
      )}
    </Shell>
  )
}

/* ----- calendar ----- */
const VIDEO_LABEL: Record<string, string> = {
  none: 'No video link',
  teams: 'Microsoft Teams',
  meet: 'Google Meet',
}
function CalendarDraftCard({ meta, sending, sent, onSend, taskNumber, draftId }: CardProps) {
  const date = typeof meta?.date === 'string' ? meta.date : ''
  const time = typeof meta?.time === 'string' ? meta.time : ''

  // Video-conferencing provider selector. Persists to the draft on change so the
  // send path (draft_send._send_calendar) attaches the right link. Everything
  // else on the card comes from eventFacts: the server sends those same facts.
  const [videoProvider, setVideoProvider] = useState<string>(() => eventFacts(meta).video)
  const [savingVideo, setSavingVideo] = useState(false)
  const facts = eventFacts({ ...meta, video_provider: videoProvider })
  const [vpError, setVpError] = useState<string | null>(null)
  const canEditVideo = Boolean(taskNumber != null && draftId) && !sent
  async function saveProvider(v: string) {
    const before = videoProvider
    setVideoProvider(v)
    setVpError(null)
    if (taskNumber == null || !draftId) return
    setSavingVideo(true)
    try {
      await updateDraft(taskNumber, draftId, { video_provider: v as 'none' | 'teams' | 'meet' })
      window.dispatchEvent(new CustomEvent('echo-thread-reload')) // Send returns the served card
    } catch (e) {
      setVideoProvider(before)
      setVpError(e instanceof Error ? e.message : 'Could not save video option')
    } finally {
      setSavingVideo(false)
    }
  }

  return (
    <Shell
      label={<><Calendar size={14} weight="duotone" className="text-blue" />Calendar invite</>}
      accent="blue"
      flush
      footer={facts.problem && !sent
        ? <CannotSend why={`${facts.problem}.`} />
        : <SendButton sending={sending || savingVideo} sent={sent} onSend={onSend} label="Send invite" color="blue" />}
    >
      <div className="px-4 py-3">
        <p className="text-[18px] font-medium leading-snug text-ink">{facts.title || 'Untitled event'}</p>
      </div>
      <div className="divide-y divide-line px-4 text-[14px]">
        <div className="flex items-center gap-3 py-2">
          <span className="inline-flex h-6 w-6 shrink-0 items-center justify-center"><Clock size={14} weight="duotone" className="text-blue" /></span>
          <div className="flex flex-wrap items-center gap-1.5">
            {date && <span className="font-medium text-ink tnum">{date}</span>}
            {date && time && <span className="text-ink-muted">·</span>}
            {time && <span className="text-ink-soft tnum">{time}</span>}
            {(date || time) && <span className="text-ink-muted">·</span>}
            <span className="text-ink-soft tnum">{lengthInWords(facts.minutes)}</span>
          </div>
        </div>
        {/* Video conferencing — pick a provider; the link is provisioned on send. */}
        <div className="flex items-center gap-3 py-2">
          <span className="inline-flex h-6 w-6 shrink-0 items-center justify-center"><VideoCamera size={14} weight="duotone" className="text-purple" /></span>
          {canEditVideo ? (
            <select
              value={videoProvider}
              onChange={e => saveProvider(e.target.value)}
              aria-label="Video conferencing"
              className="rounded-pill border border-line bg-canvas px-2 py-0.5 text-[13px] text-ink-soft focus:outline-none focus-visible:ring-2 focus-visible:ring-sage"
            >
              <option value="none">No video link</option>
              <option value="teams">Microsoft Teams</option>
              <option value="meet">Google Meet</option>
            </select>
          ) : (
            <span className="text-ink-soft">{VIDEO_LABEL[videoProvider] ?? 'No video link'}</span>
          )}
          {vpError && <span className="text-2xs text-red">{vpError}</span>}
        </div>
        {facts.attendees.length > 0 && (
          <div className="flex items-center gap-3 py-2">
            <span className="inline-flex h-6 w-6 shrink-0 items-center justify-center"><At size={14} weight="bold" className="text-green" /></span>
            <div className="flex min-w-0 flex-wrap items-center gap-1.5"><AddressChips people={facts.attendees} /></div>
          </div>
        )}
        {facts.location && (
          <div className="flex items-center gap-3 py-2">
            <span className="inline-flex h-6 w-6 shrink-0 items-center justify-center"><MapPin size={14} weight="duotone" className="text-orange" /></span>
            <span className="text-ink">{facts.location}</span>
          </div>
        )}
      </div>
      {facts.text && (
        <div className="px-4 py-3">
          <p className="whitespace-pre-wrap text-[14px] leading-[1.55] text-ink-soft [overflow-wrap:anywhere]">{facts.text}</p>
        </div>
      )}
    </Shell>
  )
}

type CardProps = {
  meta: DraftMeta | undefined
  sending: boolean
  sent: boolean
  onSend: () => void
  taskNumber?: number | string
  draftId?: string
}

/** True when a draft can be edited in place: it's email-shaped and we have a
 *  draft_id to PATCH against. Anything else falls back to the read-only card.
 *  (Slack/calendar drafts and email drafts without an id have no write-back
 *  endpoint yet — B2 scope is the email draft only.) */
function isEditableEmail(meta: DraftMeta | undefined, draftId: string | undefined): draftId is string {
  if (!draftId) return false
  // Accept both 'email' and 'email_reply' (and empty, which defaults to email).
  const t = String(meta?.type ?? '').toLowerCase()
  return t === '' || t.startsWith('email')
}

/** Wraps a DraftCard with its own send state so each draft tracks its own
 *  in-flight / sent status. Editable email drafts render the inline-editable
 *  artifact with server write-back; everything else degrades to the read-only
 *  B1 card. */
export function DraftCardContainer({
  taskNumber,
  rowId,
  draftId,
  meta,
  onSend,
  onDiscard,
}: {
  taskNumber: number | string
  rowId?: number
  draftId: string | undefined
  meta: DraftMeta | undefined
  onSend: (snapshot?: DraftSendSnapshot) => Promise<void>
  onDiscard?: () => Promise<void>
}) {
  const [sending, setSending] = useState(false)
  // Seed from the server-persisted flag so a sent draft still reads as "sent"
  // when the task is re-opened (parity with the email card).
  const [sent, setSent] = useState<boolean>(() =>
    Boolean((meta as { sent?: boolean } | undefined)?.sent),
  )
  // Sync when the fresh server load lands after a stale-cache mount (the
  // useState initializer runs once) — else a sent card reverts to Send/Discard
  // on navigate-back (persistence).
  useEffect(() => {
    if ((meta as { sent?: boolean } | undefined)?.sent) setSent(true)
  }, [meta])
  const [error, setError] = useState<string | null>(null)

  async function handleSend() {
    setSending(true)
    setError(null)
    try {
      await onSend({ shown: asShown(meta) })
      setSent(true)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Send failed')
    } finally {
      setSending(false)
    }
  }

  const _type = (meta?.type ?? 'email').toString().toLowerCase()
  if (_type === 'schedule' && rowId != null) {
    return (
      <ScheduleCard
        taskNumber={taskNumber}
        rowId={rowId}
        meta={meta as Record<string, unknown> | undefined}
      />
    )
  }
  // SELF-DRIVING: Neo's suggestion of the human's OWN next message. Its Send
  // is inward (the ordinary composer), so it never touches the outward-send
  // pipeline the other branches here resolve into.
  if (_type === 'selfdrive' && draftId) {
    return (
      <SelfDriveCard
        taskNumber={taskNumber}
        draftId={draftId}
        meta={meta}
        onSend={async () => { await onSend({ shown: asShown(meta) }) }}
        onDiscard={onDiscard}
      />
    )
  }
  if (_type === 'buffer' && draftId) {
    return (
      <EditableBufferDraftCard
        taskNumber={taskNumber}
        draftId={draftId}
        meta={meta}
        onSend={onSend}
        onDiscard={onDiscard}
      />
    )
  }
  if ((_type === 'slack' || _type === 'teams' || _type === 'imessage') && draftId) {
    return (
      <EditableChatDraftCard
        taskNumber={taskNumber}
        draftId={draftId}
        meta={meta}
        kind={_type as 'slack' | 'teams' | 'imessage'}
        onSend={onSend}
        onDiscard={onDiscard}
      />
    )
  }

  if (isEditableEmail(meta, draftId)) {
    return (
      <EditableEmailDraftCard
        taskNumber={taskNumber}
        draftId={draftId}
        meta={meta}
        onSend={onSend}
        onDiscard={onDiscard}
      />
    )
  }

  return (
    <div>
      <DraftCard meta={meta} sending={sending} sent={sent} onSend={handleSend} taskNumber={taskNumber} draftId={draftId} />
      {error && (
        <p className="ml-12 mt-1 px-4 text-2xs text-red sm:px-8">{error}</p>
      )}
    </div>
  )
}

/** The card's branch name opens that build's own page, /settings/build/<branch>
 *  (steps, commits, gate verdicts) — the same target the Build list and Neo
 *  updates already link to. Underlined, not hover-only: the
 *  card is read on a phone. Outside a router (jsdom card scans) it stays text. */
function BuildLink({ branch }: { branch: string }) {
  const inRouter = useInRouterContext()
  const label = <code className="text-[12px] text-ink-soft">{branch}</code>
  if (!branch || !inRouter) return label
  return (
    <Link to={`/settings/build/${branch}`} data-testid="selfmod-build-link"
          className="min-w-0 break-all underline decoration-ink-muted/50 underline-offset-2 hover:decoration-ink-soft">
      {label}
    </Link>
  )
}
