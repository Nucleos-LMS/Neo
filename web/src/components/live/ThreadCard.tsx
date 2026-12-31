import { useCallback, useEffect, useRef, useState } from 'react'
import { startPoll } from '../../lib/poll'
import { Link, useNavigate } from 'react-router-dom'
import { ArrowRight, ArrowUpRight, PaperPlaneTilt } from '@phosphor-icons/react'
import clsx from 'clsx'
import { AccentButton } from '../ui'
import type { Msg, SecretMeta, DraftSendSnapshot, ThreadCardPayload } from '../../lib/api'
import {
  getThreadCard, sendDraft, discardDraft, confirmAction, dismissAction, postMessage,
} from '../../lib/api'
import { Markdown } from '../Markdown'
import { CardFooter } from './CardChrome'
import { DraftCardContainer } from './DraftCard'
import { ActionConfirmCard } from './ActionConfirmCard'
import { ConnectCard } from './ConnectCard'
import { SecretCard } from './SecretCard'
import { fmtMsgTime } from '../../lib/live'
import { useHandsFree } from '../../lib/handsFree'
import { useThreadNav } from '../../lib/threadNav'
import { isOwnerMsg } from '../../lib/legacyNames'

/**
 * ONE OTHER THREAD, SHOWN AND ANSWERABLE FROM HERE.
 *
 * Running a hub thread over a dozen live ones: *"a response
 * card that shows the last thread from Neo, clicking on it to open that
 * thread directly. If it does have any cards, it shows it with that last
 * message too. And then leaves a response field for me to do a next step."*
 *
 * Three decisions worth keeping:
 *
 *  1. NOTHING IS COPIED. The card meta holds a task number and Neo's
 *     suggested next step; the message and the cards come from
 *     GET /tasks/{n}/threadcard on every render. The digest it replaces
 *     pasted another thread's text into this one, where it went stale
 *     silently and could not be acted on.
 *  2. THE NESTED CARDS ARE THE REAL CARDS, bound to the TARGET task. Approve
 *     here and the one draft in that thread settles — there is no second row
 *     and no second draft_id. Carrying a copy of an approval card forward was
 *     the previous workaround and it produced two cards for one decision.
 *  3. THE REPLY GOES THROUGH THE ORDINARY MESSAGE ENDPOINT, so a reply typed
 *     from the hub is the same event as one typed in the thread: same auth,
 *     same worker dispatch, same mirroring out to Slack/Teams.
 */
export function ThreadCard({
  meta,
  hubTaskNumber,
}: {
  meta: Record<string, unknown> | undefined
  /** The thread the card is being DISPLAYED in — only used to refuse a card
   *  that points at itself (which would recurse). */
  hubTaskNumber: number | string
}) {
  const target = Number(meta?.task ?? 0)
  // A card pointing nowhere, or at the thread it sits in, renders nothing —
  // and must not fetch/poll either (hooks still run; the effect no-ops).
  const valid = Number.isFinite(target) && target > 0 && String(target) !== String(hubTaskNumber)
  const note = typeof meta?.note === 'string' ? meta.note : ''
  // A NAVIGATION card ("take me to…", a thread Neo just made): the server
  // keeps `navigate` only when the target is readable by this thread's owner.
  const navigates = meta?.navigate === true
  const hf = useHandsFree()
  const nav = useThreadNav()
  const navigate = useNavigate()
  const counting = navigates && nav?.autoNav?.target === target ? nav.autoNav : null
  // Opening the target while hands-free runs goes through the voice switch
  // path, so the mic and audio travel with you (lib/voiceCarry). A plain
  // <Link> unmounted the session with no hand-off.
  const openTarget = useCallback(() => {
    nav?.cancelAutoNav()
    if (hf?.active && nav) nav.go(target)
    else navigate(`/tasks/${target}`)
  }, [hf?.active, nav, navigate, target])
  const [data, setData] = useState<ThreadCardPayload | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [reply, setReply] = useState('')
  const [posting, setPosting] = useState(false)
  const [posted, setPosted] = useState(false)
  // Fast-poll window: after the viewer replies from the card, poll quickly so
  // their message, the thread's thinking beat, and Neo's answer all show up
  // here without waiting out the slow board cadence.
  const [fastUntil, setFastUntil] = useState(0)
  const alive = useRef(true)

  const load = useCallback(
    async (signal?: AbortSignal) => {
      if (!valid) return
      try {
        const d = await getThreadCard(target, signal)
        if (alive.current) {
          setData(d)
          setErr(null)
        }
      } catch (e) {
        // A 404 here is the honest answer for a task the viewer may not read:
        // show the pointer, not the contents.
        if (alive.current) setErr(e instanceof Error ? e.message : 'unavailable')
      }
    },
    [target, valid],
  )

  // Slow poll by default: the hub is a standing board, not a live transcript.
  // While the target thread is actually WORKING (or the viewer just replied
  // from here), tighten to a few seconds so the thinking beat and Neo's
  // answer stream into the card — then relax again when the run ends.
  const fastPoll = Boolean(data?.is_live) || Date.now() < fastUntil
  // Through startPoll: never overlapping, bounded, capped
  // page-wide — a hub of standing cards must not be able to hold every
  // browser connection while a backend is slow.
  useEffect(() => {
    if (!valid) return
    alive.current = true
    const h = startPoll(signal => load(signal), { intervalMs: fastPoll ? 5000 : 30000 })
    return () => {
      alive.current = false
      h.stop()
    }
  }, [load, valid, fastPoll])

  if (!valid) return null

  const denied = Boolean(err && !data)
  // Access denied means the viewer may not read the target: the header shows
  // only the bare task number — never a meta-carried title (the meta is
  // visible to anyone who can see the HUB, but it must not leak the target's
  // title, and a real-title fallback would be an existence oracle).
  const title = data?.title
    || (!denied && typeof meta?.title === 'string' ? meta.title : '')
    || `Task ${target}`
  // ONLY THE MOST RECENT MESSAGE (owner: "Show only the most
  // recent message. If a more recent message comes, replace it and hide the
  // last one. You wanna see more? Go to the thread."). The server still sends
  // the exchange since Neo last spoke; the card shows just its newest entry —
  // Neo's answer, or the viewer's reply while Neo is still thinking — clamped
  // to a few lines. More context is one tap away in the thread itself.
  const tail: Msg[] = data?.tail?.length ? data.tail : data?.last ? [data.last] : []
  const lastTail = tail.length ? tail[tail.length - 1] : undefined
  const latest = lastTail
  // Same rule for the nested cards: the newest pending one stays actionable
  // here; the rest are counted and live in the thread.
  const pendingCards = data?.cards ?? []
  const newestCard = pendingCards.length ? pendingCards[pendingCards.length - 1] : undefined
  const olderCards = Math.max(0, pendingCards.length - 1)
  // Thinking row: only while the worker is live — the current progress beat
  // when there is one, else a plain "Thinking…" once the viewer's reply is
  // the newest message (Neo owes an answer).
  const thinking = data?.is_live
    ? (data.working || '').replace(/^⏳\s*/, '').trim()
      || (lastTail && (isOwnerMsg(lastTail) || lastTail.is_participant) ? 'Thinking…' : '')
    : ''

  async function handleReply() {
    const text = reply.trim()
    if (!text || posting) return
    setPosting(true)
    try {
      // forceNew: from a hub card the target thread is explicit — topic
      // routing must never redirect (or needs_disambiguation-drop) the reply.
      await postMessage(target, text, { forceNew: true })
      setReply('')
      setPosted(true)
      setFastUntil(Date.now() + 120000)
      setTimeout(() => alive.current && setPosted(false), 4000)
      void load()
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Could not post')
    } finally {
      setPosting(false)
    }
  }

  function renderCard(m: Msg) {
    switch (m.kind) {
      case 'draft':
        // A nested thread card is a pointer, never an ask — and letting it
        // fall through to DraftCardContainer would render a phantom empty
        // email draft with a live Send button (the server filters these too;
        // this is defense in depth).
        if ((m.draft_meta as { type?: string } | undefined)?.type === 'thread') return null
        return (
          <DraftCardContainer
            key={m.id}
            taskNumber={target}
            rowId={typeof m.id === 'number' ? m.id : undefined}
            draftId={m.draft_id}
            meta={m.draft_meta}
            onSend={(snapshot?: DraftSendSnapshot) =>
              sendDraft(target, String(m.draft_id), snapshot).then(() => undefined).finally(() => void load())
            }
            onDiscard={() => discardDraft(target, String(m.draft_id)).then(() => void load())}
          />
        )
      case 'action_confirm':
        return (
          <ActionConfirmCard
            key={m.id}
            taskNumber={target}
            actionId={String(m.action_id)}
            body={m.body}
            confirmed={m.confirmed}
            dismissed={Boolean((m.draft_meta as { dismissed?: boolean } | undefined)?.dismissed)}
            onConfirm={() => confirmAction(target, String(m.action_id)).then(() => void load())}
            onDismiss={() => dismissAction(target, String(m.action_id)).then(() => void load())}
          />
        )
      case 'connect':
        return <ConnectCard key={m.id} meta={m.draft_meta} />
      case 'secret':
        return (
          <SecretCard
            key={m.id}
            taskNumber={target}
            meta={m.draft_meta as unknown as SecretMeta}
            confirmed={m.confirmed}
          />
        )
      default:
        return null
    }
  }

  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label={`Thread ${target}`}
        className="ml-12 max-w-[40rem] overflow-hidden rounded-card border border-line bg-paper shadow-soft"
      >
        <Link
          to={`/tasks/${target}`}
          onClick={e => {
            if (!hf?.active || !nav || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return
            e.preventDefault()
            openTarget()
          }}
          className="flex items-center gap-2 border-b border-line px-4 py-2.5 transition-colors hover:bg-bubble/60"
        >
          {data?.unread ? (
            <span className="inline-block h-1.5 w-1.5 shrink-0 rounded-pill bg-blue" aria-label="Unread" />
          ) : null}
          <span className="min-w-0 flex-1 truncate text-xs font-medium text-ink">{title}</span>
          <span className="shrink-0 text-2xs uppercase tracking-wide text-ink-muted">#{target}</span>
          {data?.is_live ? (
            <span className="shrink-0 rounded-pill bg-blue/10 px-2 py-0.5 text-2xs font-medium text-blue">
              Working
            </span>
          ) : null}
          <ArrowUpRight size={14} className="shrink-0 text-ink-muted" />
        </Link>

        {navigates ? (
          <div className="flex items-center gap-2 border-b border-line px-4 py-2.5">
            <AccentButton
              accent="echo"
              weight="medium"
              hover="none"
              className="text-xs hover:opacity-90"
              onClick={openTarget}
              aria-label={`Go to task ${target}`}
              data-nav-go={target}
            >
              <span className="inline-flex items-center gap-1">
                Go to task {target}
                <ArrowRight size={12} weight="bold" />
              </span>
            </AccentButton>
            {counting ? (
              <>
                <span className="text-2xs text-ink-muted" aria-live="polite">
                  {counting.phase === 'ask' ? 'Jump there? Say yes, or cancel.' : counting.phase === 'armed' ? 'I’ll ask before jumping.' : 'Say “go” to open it.'}
                </span>
                <button
                  type="button"
                  onClick={() => nav?.cancelAutoNav()}
                  className="ml-auto rounded-pill border border-line px-2.5 py-1 text-2xs font-medium text-ink-soft hover:bg-bubble"
                >
                  Stay here
                </button>
              </>
            ) : null}
          </div>
        ) : null}

        {note ? (
          <p className="border-b border-line bg-bubble/40 px-4 py-2 text-2xs text-ink-soft">
            <span className="uppercase tracking-wide text-ink-muted">Next</span>{' '}
            {note}
          </p>
        ) : null}

        <div className="px-4 py-3">
          {err && !data ? (
            <p className="text-2xs text-ink-muted">
              Can’t read this thread from here —{' '}
              <Link to={`/tasks/${target}`} className="underline">
                open it
              </Link>
              .
            </p>
          ) : !data ? (
            <p className="text-2xs text-ink-muted">Loading…</p>
          ) : tail.length > 0 ? (
            <>
              {latest ? (() => {
                const m = latest
                const mine = Boolean(isOwnerMsg(m))
                const participant = Boolean(m.is_participant)
                if (mine || participant) {
                  // The viewer's (or a teammate's) reply — a chat bubble, shown
                  // until Neo's answer replaces it.
                  return (
                    <div key={m.id} data-threadcard-latest className={clsx('flex', mine ? 'justify-end' : 'justify-start')}>
                      <div className="line-clamp-4 max-w-[85%] rounded-card bg-blue/10 px-2.5 py-1.5 text-xs leading-relaxed text-ink [&_p]:my-0.5">
                        {participant && m.author_name ? (
                          <p className="mb-0.5 text-2xs font-medium uppercase tracking-wide text-ink-muted">
                            {m.author_name}
                          </p>
                        ) : null}
                        <Markdown text={m.body || ''} />
                      </div>
                    </div>
                  )
                }
                return (
                  <div
                    key={m.id}
                    data-threadcard-latest
                    className="line-clamp-4 text-xs leading-relaxed text-ink-soft [&_p]:my-1"
                  >
                    <Markdown text={m.body || ''} />
                  </div>
                )
              })() : null}
              {thinking ? (
                <p className="mt-2 flex items-center gap-1.5 text-2xs text-ink-muted">
                  <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-pill bg-blue" aria-hidden />
                  <span className="animate-pulse">{thinking}</span>
                </p>
              ) : lastTail?.created_at ? (
                <p className="mt-1.5 text-2xs text-ink-muted">{fmtMsgTime(lastTail.created_at)}</p>
              ) : null}
            </>
          ) : thinking ? (
            <p className="flex items-center gap-1.5 text-2xs text-ink-muted">
              <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-pill bg-blue" aria-hidden />
              <span className="animate-pulse">{thinking}</span>
            </p>
          ) : (
            <p className="text-2xs text-ink-muted">No reply from Neo yet.</p>
          )}
        </div>

        {data && data.cards.length > 0 ? (
          <div className="space-y-2 border-t border-line bg-bubble/30 py-3 [&_article]:ml-0 [&_.px-4.sm\\:px-8]:px-0">
            {newestCard ? renderCard(newestCard) : null}
            {olderCards > 0 ? (
              <Link
                to={`/tasks/${target}`}
                onClick={e => {
                  if (!hf?.active || !nav || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return
                  e.preventDefault()
                  openTarget()
                }}
                className="block px-4 text-2xs uppercase tracking-wide text-ink-muted underline"
                data-threadcard-more-cards={olderCards}
              >
                {olderCards} more {olderCards === 1 ? 'card' : 'cards'} in the thread
              </Link>
            ) : null}
          </div>
        ) : null}

        {denied ? null : (
        <CardFooter>
          <div className="flex w-full items-end gap-2">
            <textarea
              value={reply}
              onChange={e => setReply(e.target.value)}
              onKeyDown={e => {
                if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
                  e.preventDefault()
                  void handleReply()
                }
              }}
              rows={1}
              placeholder={`Reply in #${target}…`}
              className="min-h-[2rem] flex-1 resize-y rounded-card border border-line bg-paper px-2.5 py-1.5 text-xs text-ink placeholder:text-ink-muted focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
            />
            <AccentButton
              weight="medium"
              uppercase
              hover="none"
              onClick={() => void handleReply()}
              disabled={posting || !reply.trim()}
              className={clsx(
                'shrink-0',
                'transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
                posting || !reply.trim() ? 'opacity-50' : 'hover:brightness-110',
              )}
            >
              <PaperPlaneTilt size={14} weight="fill" />
              {posting ? 'Sending…' : posted ? 'Sent' : 'Reply'}
            </AccentButton>
          </div>
        </CardFooter>
        )}
      </article>
      {err && data ? <p className="ml-12 mt-1 px-4 text-2xs text-red sm:px-8">{err}</p> : null}
    </div>
  )
}
