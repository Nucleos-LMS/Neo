import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { pinRepliesUnderSource } from '../lib/pinReplies'
import clsx from 'clsx'
import { AccentButton } from '../components/ui'
import { useParams, Link, useNavigate, useLocation } from 'react-router-dom'
import { useHeaderAutoRun, type HeaderAction } from '../lib/headerExpand'
import { CaretLeft, SidebarSimple, X } from '@phosphor-icons/react'
import { useTabs } from '../lib/tabs'
import { TaskHeader, type LiveState } from '../components/TaskHeader'
import { RainbowRule } from '../components/RainbowRule'
import { Composer } from '../components/Composer'
import { NeoThinking } from '../components/NeoThinking'
import { TaskGateScreen, type TaskGate } from '../components/TaskGateScreen'
import { MessageList } from '../components/live/MessageList'
import { HandsFreeProvider } from '../components/HandsFreeProvider'
import { RecordingNoticeWithoutChat } from '../components/HandsFreeToggle'
import { useCallSession } from '../hooks/useCallSession'
import { CallAutoStart } from '../components/CallAutoStart'
import { VoiceThreadBridge, SwitchedFromLink, JumpAskCard } from '../components/VoiceThreadBridge'
import { useVoiceThreads } from '../hooks/useVoiceThreads'
import { ThreadNavContext, type ThreadNav } from '../lib/threadNav'
import { speakableItems } from '../lib/speakable'
import { openCards } from '../lib/voiceCards'
import { asShown } from '../lib/shownCard'
import { ConnectedChannels } from '../components/live/ConnectedChannels'
import { ParticipantsRow } from '../components/live/ParticipantsRow'
import { CopyTaskLinkButton } from '../components/live/CopyTaskLinkButton'
import {
  ApiError,
  getTask,
  taskNoAccessOf,
  getMessagesSince,
  getMessagesBefore,
  postMessage,
  sendDraft,
  type DraftSendSnapshot,
  discardDraft,
  confirmAction,
  dismissAction,
  deleteTask,
  updateTaskSummary,
  renameTaskTitle,
  setTaskModel,
  setTaskRuntime,
  setTaskStarred,
  setSelfDriving,
  generateAutopilotPrompt,
  getMe,
  toggleReaction,
  setMessageFeedback,
  fetchReactionsBatch,
  editMessage,
  fetchEditedMessages,
  stopTask,
  type Msg,
  type Me,
  type TaskSummary,
  type RouteCandidate,
} from '../lib/api'
import type { AutopilotPersona } from '../lib/api'
import { announceParticipantsChanged, normalizeStatus, CURRENT_USER, personFromName } from '../lib/live'
import { getCached, setCached, invalidateCached } from '../lib/swr'
import { UserMessage } from '../components/MessageBubble'
import { useRefreshHandler } from '../lib/refresh'

import { BotBubbleMarks, useBotThread } from '../components/bots/BotThread'
import { assistantName } from '../lib/brand'
import { pollIntervalMs, startPoller, LIVE_RESYNC_MS, POST_SEND_BURST_MS } from '../lib/pollCadence'
import { useRainbowRoad } from '../lib/rainbowRoad'
import { describeDroppedUploads } from '../lib/pickedFiles'
import { isOwnerMsg } from '../lib/legacyNames'
// Newest messages fetched on open; older history pages in on scroll-back.
const TAIL_N = 60

/** How long to wait before the one automatic re-send (below). Long enough for
 *  a 5G handover or a cell re-attach to settle, short enough that the user is
 *  still watching their own bubble rather than wondering if it hung. */
const SEND_RETRY_DELAY_MS = 2000
// Re-sends after a transport failure, with growing pauses (2s, 4s, 8s). One
// retry two seconds later often lands on the same broken socket: WebKit
// re-issues a POST with an EMPTY body after a dropped keep-alive, and a
// service restart drops every open connection at once (
// "couldn't even upload these images").
const SEND_RETRIES = 3

/** Did the send die in TRANSIT, or did the server consider it and say no?
 *
 *  Only the first is worth re-sending unchanged. A truncated upload
 *  (`upload_incomplete`) and a dropped connection (status 0) are both "the
 *  bytes didn't land" — the identical request may well succeed two seconds
 *  later, and on weak signal it usually does. A 400/404/413 is a VERDICT: resending it just fails
 *  again, slower.
 *
 *  5xx is deliberately NOT retried, though it looks like it belongs. A 5xx
 *  means the request REACHED the app, so it may have committed the message row
 *  and started a turn before dying — and an auto-resend would then post it
 *  twice and run Neo twice, which for an agent that sends mail is a worse
 *  outcome than the error. It also would not help: 5xx here is a restart
 *  window, and a restart outlasts a 2-second backoff, so the retry fails too.
 *  The user gets the "Neo is updating" line and a retry button instead.
 *
 *  A send TIMEOUT is excluded for a different reason. postMessage throws a
 *  plain Error for it, so it lands here as a non-ApiError and returns false —
 *  which is what we want: the user has already waited out a 2-minute upload
 *  window, and silently starting a second one doubles a wait they are visibly
 *  enduring. Tap-to-retry is still right there. */
function isTransportFailure(e: unknown): boolean {
  if (!(e instanceof ApiError)) return false
  if (e.code === 'upload_incomplete') return true
  return e.status === 0
}

/** Per-task reading position (module-level: survives unmount/remount when
 *  cycling tabs, clears on full page reload — matching the tabs' own
 *  sessionStorage lifetime closely enough).
 *
 *  Anchored to a MESSAGE (`mid` = data-mid of the topmost visible block +
 *  its offset from the scroller top), NOT a pixel: lazy-loaded images make
 *  scrollHeight different on every remount, so a raw scrollTop restores to
 *  the wrong content. `top` is the pixel fallback if the block vanished.
 *  `stick` = the user was bottom-following when they left — judged at SAVE
 *  time, because at restore time layout is still settling and geometry lies. */
type ScrollMemo = { mid: string | null; offset: number; top: number; stick: boolean }
const savedScroll = new Map<string, ScrollMemo>()

/** A detail fetch that means "this thread can't be shown to you": 403
 *  task_no_access (an org member who isn't on it) or 404 (gone, or not
 *  something you may know exists). Anything else (5xx, offline) is
 *  transient and is NOT a gate. */
function gateOf(e: unknown): TaskGate | null {
  const na = taskNoAccessOf(e)
  if (na) return { kind: 'no_access', title: na.title, request: na.request }
  if (e instanceof ApiError && e.status === 404) return { kind: 'not_found' }
  return null
}

/** The message block whose box straddles the top of the visible thread (just
 *  under the sticky header), plus its offset — binary search over the block
 *  list (DOM order == visual order in the thread column). */
function readAnchor(scroller: HTMLElement): { mid: string | null; offset: number } {
  const els = scroller.querySelectorAll<HTMLElement>('[data-mid]')
  if (!els.length) return { mid: null, offset: 0 }
  const topEdge = scroller.getBoundingClientRect().top
  // First block whose bottom clears the sticky-header band (~120px).
  const threshold = topEdge + 120
  let lo = 0
  let hi = els.length - 1
  let hit = els.length - 1
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    if (els[mid].getBoundingClientRect().bottom > threshold) {
      hit = mid
      hi = mid - 1
    } else {
      lo = mid + 1
    }
  }
  const el = els[hit]
  return { mid: el.dataset.mid ?? null, offset: el.getBoundingClientRect().top - topEdge }
}

/** Scroll so `memo.mid`'s block sits at its remembered offset. Returns true
 *  when the anchor was found and applied (false → caller falls back). */
function applyAnchor(scroller: HTMLElement, memo: ScrollMemo): boolean {
  if (!memo.mid) return false
  const el = scroller.querySelector<HTMLElement>(`[data-mid="${CSS.escape(memo.mid)}"]`)
  if (!el) return false
  const d =
    el.getBoundingClientRect().top - scroller.getBoundingClientRect().top - memo.offset
  if (Math.abs(d) > 1) scroller.scrollTop += d
  return true
}

/** Map an API task_kind/surface onto the TaskHeader's `source` enum. */
function headerSource(task: TaskSummary | null): 'voice' | 'slack' | 'vulcan' | 'teams' | 'triage' {
  const k = (task?.task_kind ?? '').toLowerCase()
  if (k === 'voice') return 'voice'
  if (k === 'slack') return 'slack'
  if (k === 'teams') return 'teams'
  if (k === 'triage') return 'triage'
  return 'vulcan'
}

type CachedDetail = {
  task: TaskSummary | null
  messages: Msg[]
  last_id: number | string | null
  is_live: boolean
  /** The cached rows are a ?tail window with older history above it (the
   *  page's own open and lib/prefetch both cache a tail). Seeds hasMoreRef,
   *  so a thread painted from cache can still scroll back. */
  has_more_before?: boolean
}

export function TaskChatPage({
  taskNumber: taskNumberProp,
  embedded = false,
  sharedBackdrop = false,
  lane,
  onExpandAndRun,
}: {
  /** Embedded sheet only (TaskPanel): a header control whose panel cannot
   *  show inside the sheet calls this to expand to the full page and run
   *  there (see lib/headerExpand). */
  onExpandAndRun?: (action: HeaderAction) => void
  /** Render a specific task instead of reading the route param — used by the
   *  Home inline panel (TaskPanel) to host a thread without navigating. */
  taskNumber?: string
  /** Embedded mode: no route coupling — hides the back link, skips the
   *  swipe-back gesture + tab retitling, and sizes to the host container
   *  instead of the viewport/tab strip. */
  embedded?: boolean
  /** Split view: TaskDetailShell paints ONE topo + glows backdrop behind both
   *  lanes, so the thread draws none of its own (it would be a second bg). */
  sharedBackdrop?: boolean
  /** Split view: the task-list lane's state + toggle. When present, the
   *  header's left caret COLLAPSES/EXPANDS the lane in place instead of
   *  navigating to /tasks (with the browser pane open, navigating would throw
   *  the person out of the thread, and the only other collapse control
   *  is a floating button hidden behind the composer). */
  lane?: { open: boolean; toggle: () => void }
} = {}) {
  const params = useParams<{ taskNumber: string }>()
  const taskNumber = taskNumberProp ?? params.taskNumber
  // Bot-thread mode (Bots Labs): a bot's home/team thread gets its own chrome. Null for every other task.
  const bot = useBotThread(taskNumber)
  // Full Autopilot's road is opt-in (Settings -> Threads, off by default).
  const rainbowRoad = useRainbowRoad()
  const navigate = useNavigate()
  const location = useLocation()
  const { setActiveTitle } = useTabs()

  // Expand-then-act arrival: /tasks/N?open=workers from the
  // task sheet runs that header tap once here (lib/headerExpand).
  const [autoRun, clearAutoRun] = useHeaderAutoRun(embedded)

  // Swipe-back is app-wide now (lib/goBack useSwipeBack, mounted in App):
  // previous page first, /tasks only when there is no history behind this one.
  // Seed from the SWR cache so re-opening a task renders INSTANTLY (no skeleton);
  // the load effect revalidates in the background.
  const seed = taskNumber ? getCached<CachedDetail>(`task:${taskNumber}`) : undefined
  const [task, setTask] = useState<TaskSummary | null>(seed?.task ?? null)

  // Label this tab with the task's real title (falls back to #N in tabs.tsx).
  // Embedded panels must NOT rename the host page's tab.
  useEffect(() => {
    if (embedded) return
    const label = (task?.title || '').trim()
    if (label) setActiveTitle(label)
  }, [task?.title, setActiveTitle, embedded])
  /** When the router thinks the opening message continues a prior thread, we
   *  hold the typed text + candidates here and ask the user instead of sending. */
  // Messages held by the routing picker (never stored yet), oldest first.
  const routeHeldRef = useRef('')
  const [routePrompt, setRoutePrompt] = useState<
    { text: string; candidates: RouteCandidate[] } | null
  >(null)
  const [messages, setMessages] = useState<Msg[]>(seed?.messages ?? [])
  // Actionable cards still awaiting a tap that fell OUTSIDE the ?tail window
  // (server-computed on every detail fetch — deterministic, independent of
  // anything the model wrote). Rendered as the fixed strip above
  // the composer so a pending card is never off-screen on a long thread.
  // Ref mirror so scroll handlers read fresh messages without re-binding.
  const messagesRef = useRef<Msg[]>([])
  useEffect(() => { messagesRef.current = messages }, [messages])
  const [isLive, setIsLive] = useState(false)
  const [stopping, setStopping] = useState(false)
  const [loading, setLoading] = useState(!seed)
  // Detail fetch in flight (incl. a background revalidate over cached content)
  // — drives the rainbow rule under the header, so a tab that LOOKS instant
  // (cached) still shows its status/messages are being refreshed.
  const [fetching, setFetching] = useState(false)
  // Live transcript narration for the working pill (from the poll).
  const [activity, setActivity] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  // The thread can't be opened at all: you aren't on it, or it
  // doesn't exist. Replaces the WHOLE page (no header, no composer) — see
  // gateOf. Never cached: a gated load drops the task's SWR entry.
  const [gate, setGate] = useState<TaskGate | null>(null)
  // Send failures are shown INLINE (above the composer) — unlike `error`, they
  // must NOT blow away the loaded thread with the "Couldn't load this task"
  // screen (a rejected upload doesn't mean the task is broken).
  const [sendError, setSendError] = useState<string | null>(null)
  const [roomNote, setRoomNote] = useState<string | null>(null)
  // Whether the poll is currently reaching the server (false after a failed
  // poll). Drives the header's Online/Offline presence.
  const [connected, setConnected] = useState(true)
  /** Optimistic user messages awaiting server echo (keyed by temp id). */
  const [pending, setPending] = useState<Pending[]>([])
  // Signed-in identity, so the user's own messages are labeled with their name
  // (not a generic "You"). Falls back to CURRENT_USER until it resolves.
  const [me, setMe] = useState<Me | null>(null)
  useEffect(() => {
    const ctrl = new AbortController()
    getMe(ctrl.signal).then(setMe).catch(() => {})
    return () => ctrl.abort()
  }, [])
  const currentUser =
    me && (me.name || me.email)
      ? personFromName(me.name || me.email, { email: me.email, id: 'self' })
      : CURRENT_USER

  const lastIdRef = useRef<number | string | null>(seed?.last_id ?? null)
  // Last-seen reactions_version from a poll — null until the first poll
  // lands (the initial getTask load already has current reactions, so there
  // is nothing to reconcile yet).
  const reactionsVersionRef = useRef<number | null>(null)
  // Same signal for message EDITS: an edit rewrites a row in
  // place, so the since-id poll never re-sends it.
  const editsVersionRef = useRef<number | null>(null)
  const scrollAnchorRef = useRef<HTMLDivElement>(null)
  const scrollerRef = useRef<HTMLDivElement>(null)
  // The message column inside the scroller (what actually grows as cards and
  // images hydrate) — the hydration-pinning observer watches THIS.
  const threadColRef = useRef<HTMLDivElement>(null)
  // The composer overlays the bottom of the thread (it is NOT inside the
  // scroller, see the render); the thread ends with a spacer this tall.
  const composerWrapRef = useRef<HTMLDivElement>(null)
  const [composerH, setComposerH] = useState(0)
  useLayoutEffect(() => {
    const el = composerWrapRef.current
    if (!el) return
    const read = () => setComposerH(Math.ceil(el.getBoundingClientRect().height))
    read()
    if (typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(read)
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  // Track whether this is an untouched, empty "New conversation" so we can
  // clean it up if the user backs out without typing (no empty threads left
  // behind). `sentRef` flips the moment they send their first message.
  const emptyNewRef = useRef(false)
  const sentRef = useRef(false)

  // Initial load. Resets loading/error when the task param changes; this is
  // an intentional "sync external fetch into state on key change" effect.
  // TAIL LOADING: open with the newest TAIL_N and page the
  // rest in as the user scrolls back, instead of shipping + rendering a
  // 300-message thread up front. hasMoreRef gates the scroll-back fetch;
  // loadingOlder guards against firing it once per scroll frame.
  const hasMoreRef = useRef(false)
  const [loadingOlder, setLoadingOlder] = useState(false)
  useEffect(() => {
    if (!taskNumber) return
    const ctrl = new AbortController()
    const key = `task:${taskNumber}`
    // On a taskNumber CHANGE (nav between tasks), seed from cache instantly so
    // there's no skeleton flash; only show the skeleton with no cache at all.
    const cached = getCached<CachedDetail>(key)
    if (cached) {
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setTask(cached.task); setMessages(cached.messages)
      setIsLive(cached.is_live); lastIdRef.current = cached.last_id
      hasMoreRef.current = !!cached.has_more_before
      setLoading(false)
    } else {
      // eslint-disable-next-line react-hooks/set-state-in-effect -- reset on taskNumber change
      setLoading(true)
    }
    setError(null)
    setGate(null)
    // eslint-disable-next-line react-hooks/set-state-in-effect -- fetch-in-flight indicator
    setFetching(true)
    getTask(taskNumber, ctrl.signal, TAIL_N)
      .then(detail => {
        if (ctrl.signal.aborted) return
        hasMoreRef.current = !!detail.has_more_before
        setTask(detail.task)
        setMessages(detail.messages ?? [])
        setIsLive(!!detail.is_live)
        lastIdRef.current = detail.last_id
        setCached<CachedDetail>(key, {
          task: detail.task, messages: detail.messages ?? [],
          last_id: detail.last_id, is_live: !!detail.is_live,
          has_more_before: !!detail.has_more_before,
        })
        // An empty thread whose title is still the placeholder = a brand-new
        // conversation the user hasn't said anything in yet.
        const ttl = (detail.task?.title ?? '').trim().toLowerCase()
        emptyNewRef.current =
          (detail.messages?.length ?? 0) === 0 &&
          (ttl === '' || ttl === 'new conversation')
      })
      .catch(e => {
        if (ctrl.signal.aborted) return
        // No access / no such thread: this overrides cached content too. A
        // revalidate that comes back 403/404 means what's on screen must go
        // (access revoked, thread deleted) — and the cache entry with it, or
        // the next open paints it again as a normal-looking thread.
        const g = gateOf(e)
        if (g) {
          invalidateCached(key)
          setTask(null); setMessages([]); setIsLive(false)
          lastIdRef.current = null
          setGate(g)
          return
        }
        // Only surface the full error screen when there's NOTHING to show.
        // With cached content on screen, a failed revalidate (flaky LTE,
        // brief offline) must not blow away a perfectly good thread — the
        // rainbow rule simply stops, and the next poll retries.
        if (!cached) setError(e instanceof Error ? e.message : 'Failed to load task')
      })
      .finally(() => {
        if (!ctrl.signal.aborted) {
          setLoading(false)
          setFetching(false)
        }
      })
    return () => ctrl.abort()
  }, [taskNumber])

  // Keep the SWR cache fresh as the poll streams in new messages/status, so
  // re-opening this task shows the latest instantly (no refetch flash).
  useEffect(() => {
    // Only a SUCCESSFUL load is worth caching. A failed one (error, gate, or
    // no task) used to be cached as an empty thread — reopening a thread you
    // had no access to then showed a blank, normal-looking page with a live
    // composer and no error at all.
    if (!taskNumber || loading || error || gate || !task) return
    setCached<CachedDetail>(`task:${taskNumber}`, {
      task, messages, last_id: lastIdRef.current, is_live: isLive,
      has_more_before: hasMoreRef.current,
    })
  }, [taskNumber, loading, error, gate, task, messages, isLive])

  // Pull-to-refresh: full resync of the thread from the server, in place
  // (no loading skeleton — the chat stays visible). The 3s poll handles the
  // steady state; this is the manual "give me the latest right now" pull.
  const reload = useCallback(() => {
    if (!taskNumber) return Promise.resolve()
    return getTask(taskNumber, undefined, TAIL_N)
      .then(detail => {
        hasMoreRef.current = !!detail.has_more_before
        setTask(detail.task)
        setMessages(detail.messages ?? [])
        setIsLive(!!detail.is_live)
        lastIdRef.current = detail.last_id
        setError(null)
      })
      .catch(e => {
        const g = gateOf(e)
        if (g) {
          invalidateCached(`task:${taskNumber}`)
          setTask(null); setMessages([]); setIsLive(false)
          setGate(g)
        }
        // Otherwise keep the current thread on a transient failure; the poll recovers.
      })
  }, [taskNumber])

  useRefreshHandler(reload)

  // Is a hands-free session live in this thread? Read by the poll's cadence
  // (lib/pollCadence) — a ref, so flipping it never restarts the poll effect.
  const handsFreeActiveRef = useRef(false)
  const pollKickRef = useRef<(() => void) | null>(null)
  // Fast-poll window after a send, so Neo's quick reaction shows up at once.
  const burstUntilRef = useRef(0)

  // Poll for new messages while the page is open: every 3 s, every 750 ms
  // while hands-free is live.
  useEffect(() => {
    // A gated page (no access / not found) never polls: there is nothing it
    // may see, and every tick would be another 404 in the log.
    if (!taskNumber || loading || error || gate) return
    let stopped = false
    // Access revoked or thread deleted while open: swap to the gate screen,
    // drop the cache entry, and the effect's cleanup stops this poller.
    const closeGate = (g: TaskGate) => {
      if (stopped) return
      stopped = true
      invalidateCached(`task:${taskNumber}`)
      setTask(null); setMessages([]); setIsLive(false)
      lastIdRef.current = null
      setGate(g)
    }
    // The since-poll only sees NEW rows — it can never observe IN-PLACE edits
    // (a draft body respaced/updated after the card rendered, a progress note
    // rewriting itself). While the run is live — and once more when it ends —
    // re-sync the full detail so edited rows replace their stale copies
    // (mergeMessages replaces by id). This is what left a squished stale
    // draft body on the owner's phone while the DB held the fixed one.
    let lastResyncAt = Date.now()
    let wasLive = false
    const resync = async () => {
      try {
        // Tail resync: refreshes recent rows in place; pages the user already
        // scrolled in stay put (mergeMessages preserves existing ids).
        const detail = await getTask(taskNumber, undefined, TAIL_N)
        if (stopped) return
        setMessages(prev => mergeMessages(prev, detail.messages ?? []))
      } catch (e) {
        const g = gateOf(e)
        if (g) closeGate(g)
        /* else transient — the next poll retries */
      }
    }

    const tick = async () => {
      if (stopped) return
      const since = lastIdRef.current
      if (since == null) return
      try {
        const page = await getMessagesSince(taskNumber, since)
        if (stopped) return
        if (page.messages.length > 0) {
          const incoming = page.messages
          setMessages(prev => mergeMessages(prev, incoming))
          // Any optimistic user messages now confirmed by the server are
          // dropped (the server's own copy replaces them).
          setPending(prev => prev.filter(p => !pendingConfirmed(p, incoming)))
        }
        if (page.last_id != null) lastIdRef.current = page.last_id
        if (page.is_live && Date.now() - lastResyncAt >= LIVE_RESYNC_MS) {
          lastResyncAt = Date.now()
          void resync()
        }
        if (wasLive && !page.is_live) void resync() // final edits on turn end
        wasLive = !!page.is_live
        setIsLive(!!page.is_live)
        // Keep the header status pill live — without this the run finishes
        // (status=done in the DB) but the pill stays stuck on "working".
        if (page.status) {
          setTask(prev =>
            prev && prev.status !== page.status
              ? { ...prev, status: page.status as TaskSummary['status'] }
              : prev,
          )
        }
        // Fill in the tools-used strip live as Neo uses apps (tools_used is
        // written after the run; the header only had it from the initial load).
        // Title + summary are rewritten by Neo mid-thread (the TITLE/SUMMARY
        // trailer). Without this the header kept the first-load title until a
        // manual refresh.
        if (page.title != null || page.summary != null) {
          setTask(prev => {
            if (!prev) return prev
            const title = page.title ?? prev.title
            const summary = page.summary ?? prev.summary
            if (title === prev.title && summary === prev.summary) return prev
            return { ...prev, title, summary }
          })
        }
        if (page.tools) {
          setTask(prev => {
            if (!prev) return prev
            if ((prev.tools?.length ?? 0) === page.tools!.length) return prev
            return { ...prev, tools: page.tools }
          })
        }
        // Live narration for the working pill (what the run is doing NOW).
        setActivity(page.activity?.label ?? null)
        setConnected(true)
        // Reactions don't bump last_id (no new message row), so a changed
        // reactions_version is the only signal that an already-loaded
        // message's reactions moved — on another tab, another device, or a
        // teammate on a shared thread. Batch-refetch just the visible set.
        const rv = page.reactions_version ?? 0
        if (reactionsVersionRef.current !== null && rv !== reactionsVersionRef.current) {
          const ids = messagesRef.current
            .filter(m => m.kind === 'message')
            .map(m => m.id)
          if (ids.length > 0) {
            fetchReactionsBatch(taskNumber, ids)
              .then(res => {
                if (stopped) return
                setMessages(prev =>
                  prev.map(m => {
                    const r = res.reactions[String(m.id)]
                    if (r) return { ...m, reactions: r }
                    return m.reactions ? { ...m, reactions: undefined } : m
                  }),
                )
              })
              .catch(() => {
                /* transient — the next version bump retries */
              })
          }
        }
        reactionsVersionRef.current = rv
        const ev = page.edits_version ?? 0
        if (editsVersionRef.current !== null && ev !== editsVersionRef.current) {
          const ids = messagesRef.current
            .filter(m => m.kind === 'message')
            .map(m => m.id)
          if (ids.length > 0) {
            fetchEditedMessages(taskNumber, ids)
              .then(res => {
                if (stopped || !res.messages?.length) return
                setMessages(prev => mergeMessages(prev, res.messages))
              })
              .catch(() => {
                /* transient — the next version bump retries */
              })
          }
        }
        editsVersionRef.current = ev
      } catch (e) {
        // The since-poll answers a plain 404 for "not yours / gone"; the
        // detail fetch says which, so ask it once before gating.
        if (e instanceof ApiError && e.status === 404) {
          void resync()
          return
        }
        // Transient poll failure — keep polling; a 401 already redirected.
        // Flag the disconnect so the header shows "Offline".
        setConnected(false)
      }
    }

    // FAST PICKUP (lib/pollCadence): 750 ms while hands-free is live, 3 s
    // otherwise. The session start/end below kick the poller so the switch
    // takes effect at once, not after the rest of an old 3 s wait.
    const poller = startPoller(
      tick,
      () => pollIntervalMs(handsFreeActiveRef.current, Date.now() < burstUntilRef.current),
    )
    pollKickRef.current = poller.kick
    // BACK FROM THE BACKGROUND (B — the thread "froze then
    // unfroze when the app was restarted"): iOS can leave a request frozen
    // across a suspend, and nothing ever restarted the loop. Coming back to
    // the foreground (or back online) abandons that tick and polls now.
    const wake = () => {
      if (document.visibilityState === 'visible') poller.wake()
    }
    document.addEventListener('visibilitychange', wake)
    window.addEventListener('pageshow', wake)
    window.addEventListener('online', wake)
    return () => {
      stopped = true
      poller.stop()
      document.removeEventListener('visibilitychange', wake)
      window.removeEventListener('pageshow', wake)
      window.removeEventListener('online', wake)
      if (pollKickRef.current === poller.kick) pollKickRef.current = null
    }
  }, [taskNumber, loading, error, gate])

  // Drop any optimistic bubble once the server's own copy lands in `messages`
  // (regardless of which fetch brought it) — prevents the message showing twice.
  useEffect(() => {
    setPending(prev => {
      if (prev.length === 0) return prev
      const next = prev.filter(p => !pendingConfirmed(p, messages))
      return next.length === prev.length ? prev : next
    })
  }, [messages])

  // AUTO-SCROLL REMOVED: it fights the reader who scrolls up. The view NEVER moves
  // on its own while you're in a thread — no bottom-follow, no glides, no
  // observers, no watchdog. The only programmatic scrolls left:
  //   1. Opening a task: restore the remembered reading position (bottom on
  //      a first open, or if you left it at the bottom).
  //   2. Sending a message: jump down to show your own send.
  const restoredForRef = useRef<string | null>(null)
  // The scroller's box as of the last VIEWPORT REFLOW pass (below). While the
  // live box differs from it, a resize is mid-flight and the scroll recorder
  // must not judge the reader's intent from geometry that is half-updated.
  const settledBoxRef = useRef<{ w: number; h: number } | null>(null)
  // Kept for the JSX (the sticky in-scroller header wrapper).
  const headerWrapRef = useRef<HTMLDivElement>(null)

  const jumpToBottom = () => {
    const sc = scrollerRef.current
    if (sc) sc.scrollTop = sc.scrollHeight
  }

  // A bot's Chat tab is only hidden (display:none) while Team/Rounds/Plan show,
  // so the scroller loses its position. Coming back to Chat lands you at the
  // end of the thread, like a fresh open does.
  const chatHidden = !!bot.hideChat
  const wasChatHiddenRef = useRef(chatHidden)
  useEffect(() => {
    const wasHidden = wasChatHiddenRef.current
    wasChatHiddenRef.current = chatHidden
    if (!wasHidden || chatHidden) return
    const id = requestAnimationFrame(() => requestAnimationFrame(jumpToBottom))
    return () => cancelAnimationFrame(id)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chatHidden])

  // "New messages ↓" chip: with auto-scroll gone, beats
  // arriving while you read up would be invisible. When a new Neo message
  // lands and you're >200px off the bottom, a tappable chip appears above
  // the composer; it clears when tapped or when you scroll near the bottom.
  const [newBelow, setNewBelow] = useState(false)
  const lastSeenMsgIdRef = useRef<number | string | null>(null)
  useEffect(() => {
    const last = messages.length ? messages[messages.length - 1] : null
    if (!last) return
    const prev = lastSeenMsgIdRef.current
    lastSeenMsgIdRef.current = last.id
    if (prev == null || last.id === prev) return
    if (isOwnerMsg(last)) return // your own send jumps anyway
    const sc = scrollerRef.current
    if (!sc) return
    const fromBottom = sc.scrollHeight - sc.scrollTop - sc.clientHeight
    if (fromBottom > 200) setNewBelow(true)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [messages])

  // One-time position restore per task open. Retries across renders until
  // the thread has actually painted (empty DOM right after a task swap).
  useEffect(() => {
    const key = String(taskNumber ?? '')
    // Stale-DOM guard: on a tab switch the first commit still renders the
    // PREVIOUS task's messages — don't restore against the wrong geometry.
    if (task && String(task.task_number) !== key) return
    const scroller = scrollerRef.current
    if (restoredForRef.current === key) return
    const saved = savedScroll.get(key)
    if (saved != null && scroller) {
      if (!scroller.querySelector('[data-mid]')) return // not painted yet
      restoredForRef.current = key
      if (saved.stick) jumpToBottom()
      else if (!applyAnchor(scroller, saved)) scroller.scrollTop = saved.top
      return
    }
    // Fresh open (no remembered position): land at the BOTTOM — but only
    // once the thread has actually painted. Marking restored against the
    // empty loading DOM stranded every fresh open at the TOP:
    // by the time messages rendered, the restore thought its
    // job was done.
    if (loading) return
    if (messages.length > 0 && scroller && !scroller.querySelector('[data-mid]')) return
    restoredForRef.current = key
    jumpToBottom()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [messages, pending, taskNumber])

  // Record the reading position (message anchor, not pixels) so returning to
  // this task restores where you were. RECORDING ONLY — never moves the view.
  useEffect(() => {
    const scroller = scrollerRef.current
    if (!scroller) return
    const key = String(taskNumber ?? '')
    if (task && String(task.task_number) !== key) return
    let raf = 0
    const onScroll = () => {
      if (raf) return
      raf = requestAnimationFrame(() => {
        raf = 0
        // ROTATION: rotating to the side and back must keep the reading
        // position. A rotation reflows in
        // steps inside one frame: the width changes (bubbles rewrap, the
        // clamp fires a scroll event), then appViewport's rAF shrinks the
        // shell to the new screen height. This callback ran between those
        // steps and the VIEWPORT REFLOW observer, measured the thread 454px
        // "off the bottom", and recorded stick:false, so the observer then
        // left the reader wherever the rewrap dropped them. Until the
        // observer has re-pinned at the new size, keep the last intent.
        const box = settledBoxRef.current
        if (box && (box.w !== scroller.clientWidth || box.h !== scroller.clientHeight)) return
        const nearBottom =
          scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 160
        if (nearBottom) setNewBelow(false)
        const { mid, offset } = readAnchor(scroller)
        savedScroll.set(key, {
          mid, offset, top: scroller.scrollTop, stick: nearBottom,
        })
      })
    }
    scroller.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      scroller.removeEventListener('scroll', onScroll)
      if (raf) cancelAnimationFrame(raf)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskNumber])

  // SCROLL-BACK PAGING: nearing the top with older history available fetches
  // the previous page and prepends it. The scroll position is compensated by
  // the exact height the prepend added, in the same frame, so the messages
  // under the reader's thumb do not move. (Pixel math is safe here — unlike
  // a cross-mount restore, nothing else changes between the two reads.)
  useEffect(() => {
    const scroller = scrollerRef.current
    if (!scroller || !taskNumber) return
    let busy = false
    const maybeLoadOlder = async () => {
      if (busy || !hasMoreRef.current) return
      if (scroller.scrollTop > 600) return
      const oldest = messagesRef.current.find(
        m => typeof m.id === 'number' || /^\d+$/.test(String(m.id)))
      if (!oldest) return
      busy = true
      setLoadingOlder(true)
      try {
        const page = await getMessagesBefore(taskNumber, oldest.id, TAIL_N)
        hasMoreRef.current = !!page.has_more_before
        if (page.messages.length) {
          const prevHeight = scroller.scrollHeight
          const prevTop = scroller.scrollTop
          setMessages(prev => mergeMessages(page.messages, prev))
          // After React commits, keep the viewport glued to the same rows.
          requestAnimationFrame(() => {
            scroller.scrollTop = prevTop + (scroller.scrollHeight - prevHeight)
          })
        }
      } catch {
        /* transient — scrolling again retries */
      } finally {
        busy = false
        setLoadingOlder(false)
      }
    }
    const onScroll = () => void maybeLoadOlder()
    scroller.addEventListener('scroll', onScroll, { passive: true })
    return () => scroller.removeEventListener('scroll', onScroll)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskNumber, loading])

  // HYDRATION PINNING ("lazy rendering of cards ... means
  // the bottom keeps getting pushed down"). Cards, images and drafts mount
  // asynchronously AFTER the initial bottom-jump, each growing the column and
  // shoving the newest message out of view. A ResizeObserver on the content
  // re-pins to the bottom on every growth — but ONLY while the reader is
  // already near the bottom, so scrolling up to read history is never fought.
  //
  // OBSERVE THE MESSAGE COLUMN BY REF, or threads open at the
  // top. This used to observe `scroller.firstElementChild`, which
  // stopped being the content the day decorative sticky layers were added
  // ahead of it (the rainbow road, then the colour glows: a
  // zero-height div). The observer watched a box that never resizes, so
  // pinning silently died: the open-time bottom jump landed on a
  // half-hydrated column, cards then grew it by thousands of px, and the
  // reader was left near the TOP. And a single hydration step can grow the
  // column far more than any fixed px window, so "near the bottom" is judged
  // by the reader's recorded intent (`stick`, set by the scroll recorder),
  // not by a distance measured after the growth already happened.
  useEffect(() => {
    const scroller = scrollerRef.current
    const content = threadColRef.current
    if (!scroller || !content || typeof ResizeObserver === 'undefined') return
    const key = String(taskNumber ?? '')
    const ro = new ResizeObserver(() => {
      // Only once the open-time restore has run for THIS task.
      if (restoredForRef.current !== key) return
      const saved = savedScroll.get(key)
      // No record yet = a fresh open that has not scrolled: it wants bottom.
      if (saved && !saved.stick) return
      const fromBottom =
        scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight
      if (fromBottom > 0) scroller.scrollTop = scroller.scrollHeight
    })
    ro.observe(content)
    return () => ro.disconnect()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskNumber, loading, error])

  // VIEWPORT REFLOW: rotating the phone must not lose the scroll
  // position. scrollTop is a raw pixel offset; rotating (or the on-screen
  // keyboard opening/closing) changes the SCROLLER's own box size, which
  // rewraps every bubble to a new width — the same pixel offset now points at
  // different content. This watches the scroller itself (not its content, like
  // the hydration-pinning observer above), and re-anchors to the same message
  // the scroll-recording effect above has been keeping fresh all along, so the
  // reader lands back on what they were reading rather than drifting.
  useEffect(() => {
    const scroller = scrollerRef.current
    if (!scroller || typeof ResizeObserver === 'undefined') return
    const key = String(taskNumber ?? '')
    let first = true
    const settle = () => {
      settledBoxRef.current = { w: scroller.clientWidth, h: scroller.clientHeight }
    }
    settle()
    const ro = new ResizeObserver(() => {
      if (first) { first = false; settle(); return } // the observe() call itself fires once
      const saved = savedScroll.get(key)
      if (saved) {
        if (saved.stick) jumpToBottom()
        else if (!applyAnchor(scroller, saved)) scroller.scrollTop = saved.top
      }
      settle()
    })
    ro.observe(scroller)
    return () => ro.disconnect()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskNumber])

  // Clean up an untouched empty "New conversation" when leaving it, so backing
  // out without typing doesn't leave an empty thread behind. Only fires when
  // nothing was ever sent and the thread loaded empty.
  useEffect(() => {
    return () => {
      if (taskNumber && emptyNewRef.current && !sentRef.current) {
        deleteTask(taskNumber).catch(() => {})
      }
    }
  }, [taskNumber])

  const handleSend = useCallback(
    // Returns the SERVER row id of the message it created, or undefined if
    // nothing was sent (re-routed, or failed). The call transport uses it to
    // mark that row as a spoken turn — see `callSend` below.
    async (
      text: string, files?: File[], opts?: { forceNew?: boolean },
    ): Promise<number | undefined> => {
      if (!taskNumber) return undefined
      sentRef.current = true
      setSendError(null)
      emptyNewRef.current = false // it has content now — never auto-delete
      const tempId = `tmp_${Date.now()}`
      // Optimistic bubble: show the text, plus a note when files rode along so
      // the attach isn't invisible while the server processes it.
      const optimistic = files?.length
        ? [text, `📎 ${files.length} file${files.length === 1 ? '' : 's'} attached`]
            .filter(Boolean)
            .join('\n')
        : text
      setPending(prev => [...prev, {
        id: tempId, body: optimistic, state: 'sending',
        retry: { text, files, opts },
      }])
      setIsLive(true)
      // Sending jumps to the bottom so you see your own bubble land — the
      // ONE deliberate scroll left (auto-follow removed).
      requestAnimationFrame(jumpToBottom)
      try {
        // ONE automatic re-send when an ATTACHMENT send dies in transit, before
        // the bubble flips to failed. Attachments only: they are the big, slow,
        // interruptible payload, and they are what a user cannot cheaply retype
        // if we give up. The bubble stays in 'sending' across the retry, so the
        // common recoverable case now looks like a slightly slow send instead
        // of an error the user has to notice and act on. Manual tap-to-retry
        // is unchanged and still owns everything this declines to handle.
        const attempt = () => postMessage(taskNumber, text, {
          ...opts, files, onMakingRoom: setRoomNote,
        })
        const retrying = async () => {
          let last: unknown
          for (let i = 0; i <= SEND_RETRIES; i++) {
            if (i > 0) {
              await new Promise(r => setTimeout(r, SEND_RETRY_DELAY_MS * 2 ** (i - 1)))
            }
            try {
              return await attempt()
            } catch (e: unknown) {
              if (!files?.length || !isTransportFailure(e)) throw e
              last = e
            }
          }
          throw last
        }
        const res = await retrying()
        if (res.needs_disambiguation && res.candidates?.length) {
          // The router found a strong match — nothing was sent. Roll back the
          // optimistic bubble and ask the user where this belongs.
          setPending(prev => prev.filter(p => p.id !== tempId))
          setIsLive(false)
          // NEVER re-arm the leave-cleanup here: the
          // user HAS typed and sent (and may have uploaded files that are
          // already on disk). Re-arming meant navigating away from the
          // "where does this belong?" prompt deleted the thread, and the
          // message, which was never stored, was gone without a trace.
          sentRef.current = true
          emptyNewRef.current = false
          // Carry the WHOLE held conversation, not just this message:
          // every send while the picker is open is re-routed and,
          // because nothing is stored yet, used to REPLACE the held text, so
          // picking a thread forwarded only the user's latest reply.
          const held = routeHeldRef.current
            ? `${routeHeldRef.current}\n\n${text}` : text
          routeHeldRef.current = held
          setRoutePrompt({ text: held, candidates: res.candidates })
          return undefined
        }
        // Poll from BEFORE our own user row (message_id - 1), not from
        // res.last_id. last_id points AT (or past) our message, so the next
        // poll would skip the server's copy of it — the optimistic bubble then
        // never reconciles and renders stranded BELOW Neo's reply (the
        // out-of-order bug). Re-fetching our own row fixes both order + dedupe.
        const uid = typeof res.message_id === 'number'
          ? res.message_id
          : Number(res.message_id)
        // Poll fast for a moment: Neo's quick reaction to this message
        // (rule path: already stored; model path: lands in ~1 s).
        burstUntilRef.current = Date.now() + POST_SEND_BURST_MS
        pollKickRef.current?.()
        if (Number.isFinite(uid)) {
          lastIdRef.current = uid - 1
          // Tag the optimistic bubble with its server row id so it reconciles by
          // id (not body) — the fix for attachments, whose server body differs.
          setPending(prev =>
            prev.map(p => (
              p.id === tempId ? { ...p, serverId: uid, state: undefined } : p
            )),
          )
        } else if (res.last_id != null) {
          lastIdRef.current = res.last_id
          setPending(prev =>
            prev.map(p => (p.id === tempId ? { ...p, state: undefined } : p)),
          )
        }
        // The message was stored, but if the server kept fewer files than we
        // sent, SAY SO. Several phone photos went in one send, two
        // arrived, and nothing told the sender the rest never made it.
        const dropped = describeDroppedUploads(files?.length ?? 0, res)
        if (dropped) setSendError(dropped)
        return Number.isFinite(uid) ? uid : undefined
      } catch (e) {
        // KEEP the bubble, flip it to failed-with-retry — rolling it back made
        // a dead send look like Neo ignoring the user. Inline error too.
        setPending(prev =>
          prev.map(p => (p.id === tempId ? { ...p, state: 'failed' } : p)),
        )
        // Every message that reaches here is already human copy: api.ts maps
        // the server's code through ERROR_COPY (and 502/503 + network failure
        // to the "Neo is updating" line) before it ever becomes an Error, so
        // the banner can render it verbatim. The 413 case used to be special-
        // cased here; the server's own detail names the actual size limit,
        // which is the more useful sentence.
        setSendError(
          e instanceof Error && e.message ? e.message : 'Failed to send message',
        )
        return undefined
      } finally {
        setRoomNote(null)
      }
    },
    [taskNumber],
  )

  // Resolve the routing prompt: continue the matched thread (carry the text
  // over and auto-send there; this empty thread is deleted right away), or
  // force the message to stay here.
  const continueInThread = useCallback(
    (n: number, text: string) => {
      routeHeldRef.current = ''
      setRoutePrompt(null)
      // The held text is carried to thread n, and nothing was ever stored
      // here (the router only fires while this thread has no rows), so this
      // thread is an empty shell. Delete it, or it sits in Open as
      // "New conversation" forever. The 3903 rule
      // (never auto-delete after the picker) still holds for navigating AWAY
      // from the picker; this is only the explicit "continue there" choice.
      if (taskNumber && String(taskNumber) !== String(n)) deleteTask(taskNumber).catch(() => {})
      navigate(`/tasks/${n}`, { state: { autosend: text } })
    },
    [navigate, taskNumber],
  )
  const keepHere = useCallback(
    (text: string) => {
      routeHeldRef.current = ''
      setRoutePrompt(null)
      void handleSend(text, undefined, { forceNew: true })
    },
    [handleSend],
  )

  // If we arrived here via "continue in this thread", auto-send the carried
  // text once (the target thread already has history, so it won't re-route).
  const autosentRef = useRef(false)
  useEffect(() => {
    const carried = (location.state as { autosend?: string } | null)?.autosend
    if (carried && !autosentRef.current && !loading) {
      autosentRef.current = true
      // Clear history state so a refresh doesn't resend.
      navigate(location.pathname, { replace: true, state: null })
      void handleSend(carried, undefined, { forceNew: true })
    }
  }, [location, loading, navigate, handleSend])

  // Cards that mutate the thread server-side (reply split-button) announce it
  // here; a full reload surfaces the new draft card immediately instead of on
  // the next poll tick.
  useEffect(() => {
    const onReload = () => void reload()
    window.addEventListener('echo-thread-reload', onReload)
    return () => window.removeEventListener('echo-thread-reload', onReload)
  }, [reload])

  // Interrupt a live turn (a 13-minute silent lockup
  // with no way to cut it off). Kills the worker process server-side and
  // posts a stop note; the next poll flips isLive off on its own, but we
  // also clear it immediately so the control doesn't linger mid-request.
  const handleStop = useCallback(async () => {
    if (taskNumber == null || stopping) return
    setStopping(true)
    try {
      await stopTask(taskNumber)
      setIsLive(false)
      void reload()
    } catch {
      // Poll will reconcile either way; no extra error surface for a Stop tap.
    } finally {
      setStopping(false)
    }
  }, [taskNumber, stopping, reload])

  const handleSendDraft = useCallback(
    async (draftId: string, snapshot?: DraftSendSnapshot) => {
      if (!taskNumber) return
      try {
        await sendDraft(taskNumber, draftId, snapshot)
      } catch (e) {
        // draft_not_found: the card's backing row is GONE — discarded or
        // retired from another device/session. A discard DELETES the row, and
        // the since-poll only delivers new rows, so this page kept rendering
        // a ghost card ("Send as me" on a
        // self-driving card 404ed with the raw error code). Resync so the
        // dead card leaves the screen, and say what actually happened.
        if (e instanceof ApiError && e.code === 'draft_not_found') {
          await reload()
          throw new Error('This card was already retired (discarded or superseded elsewhere) — thread refreshed.')
        }
        // The card is not what this page displayed: show the current one.
        if (e instanceof ApiError && e.code === 'card_changed') await reload()
        throw e
      }
      // The send updates the draft row IN PLACE (flips it to sent, stamps a
      // result like a YouTube watch URL). The since-poll only sees NEW rows, so
      // outside a live turn that in-place edit would never reach the card —
      // full-resync now so the sent state + link render right after the tap.
      await reload()
    },
    [taskNumber, reload],
  )

  const handleDiscardDraft = useCallback(
    async (draftId: string) => {
      if (!taskNumber) return
      try {
        await discardDraft(taskNumber, draftId)
      } catch (e) {
        // Already gone (retired elsewhere) — the user's goal is met; just
        // drop the ghost card instead of surfacing an error.
        if (!(e instanceof ApiError && e.code === 'draft_not_found')) throw e
      }
      // Optimistically drop the draft row; the poll reconciles (the server
      // deleted it + appended a "Draft discarded" note).
      setMessages(prev => prev.filter(m => !(m.kind === 'draft' && String(m.draft_id) === draftId)))
    },
    [taskNumber],
  )

  const handleConfirmAction = useCallback(
    async (actionId: string) => {
      if (!taskNumber) return
      await confirmAction(taskNumber, actionId)
      // A share-proposal card performs the share server-side on confirm
      // (routes/tasks.py `_confirm_task_action`), so the header's shared-members
      // chips are now stale. Announce unconditionally rather than sniffing the
      // `share-` action-id prefix: one small GET per tap, and it can't silently
      // regress if the server renames the prefix.
      announceParticipantsChanged(taskNumber)
      // Patch the message row so the answer lands in React state AND the SWR
      // cache (the cache-sync effect reads `messages`). Without this, the
      // since-poll never re-delivers the edited row and navigating back
      // re-mounted the card as unanswered.
      setMessages(prev => prev.map(m =>
        m.kind === 'action_confirm' && String(m.action_id) === actionId
          ? { ...m, confirmed: true }
          : m,
      ))
    },
    [taskNumber],
  )

  const handleDismissAction = useCallback(
    async (actionId: string) => {
      if (!taskNumber) return
      await dismissAction(taskNumber, actionId)
      setMessages(prev => prev.map(m =>
        m.kind === 'action_confirm' && String(m.action_id) === actionId
          ? { ...m, draft_meta: { ...(m.draft_meta ?? {}), dismissed: true } }
          : m,
      ))
    },
    [taskNumber],
  )

  // Optimistic toggle: flip the pill immediately (so a tap feels instant),
  // then reconcile with the server's aggregated list — which also catches
  // another tab/device having already toggled this same reaction since the
  // last poll. A failed request reverts to the pre-tap snapshot.
  const handleToggleReaction = useCallback(
    (messageId: string, emoji: string) => {
      if (!taskNumber) return
      const email = (me?.email || '').trim().toLowerCase()
      let reverted: Msg[] | null = null
      setMessages(prev => {
        reverted = prev
        return prev.map(m => {
          if (String(m.id) !== messageId) return m
          const existing = m.reactions ?? []
          const row = existing.find(r => r.emoji === emoji)
          let next
          if (row?.mine) {
            // Remove my reaction; drop the row entirely if I was the only one.
            next = row.count <= 1
              ? existing.filter(r => r.emoji !== emoji)
              : existing.map(r =>
                  r.emoji === emoji
                    ? { ...r, count: r.count - 1, mine: false, reactors: r.reactors.filter(x => x !== email) }
                    : r,
                )
          } else if (row) {
            next = existing.map(r =>
              r.emoji === emoji
                ? { ...r, count: r.count + 1, mine: true, reactors: [...r.reactors, email] }
                : r,
            )
          } else {
            next = [...existing, { emoji, count: 1, mine: true, reactors: [email] }]
          }
          return { ...m, reactions: next }
        })
      })
      toggleReaction(taskNumber, messageId, emoji)
        .then(res => {
          setMessages(prev =>
            prev.map(m => (String(m.id) === messageId ? { ...m, reactions: res.reactions } : m)),
          )
        })
        .catch(() => {
          if (reverted) setMessages(reverted)
        })
    },
    [taskNumber, me],
  )

  // Thumbs feedback on a Neo message (the debugging widget): same optimistic
  // shape as reactions — flip locally, reconcile with the server's list,
  // revert on failure. Tapping the stored verdict again clears it.
  // Edit one of MY earlier messages. Not optimistic: the server
  // is author-only and re-projects the row, so swap in what it returns. A
  // rejection propagates so the inline editor stays open with the error.
  const handleEditMessage = useCallback(
    async (messageId: string, text: string) => {
      if (!taskNumber) return
      const res = await editMessage(taskNumber, messageId, text)
      const updated = res.message
      if (updated) {
        setMessages(prev => prev.map(m => (String(m.id) === messageId ? { ...m, ...updated } : m)))
      }
    },
    [taskNumber],
  )

  const handleSetFeedback = useCallback(
    (messageId: string, verdict: 'up' | 'down') => {
      if (!taskNumber) return
      const email = (me?.email || '').trim().toLowerCase()
      let reverted: Msg[] | null = null
      setMessages(prev => {
        reverted = prev
        return prev.map(m => {
          if (String(m.id) !== messageId) return m
          const others = (m.feedback ?? []).filter(f => !f.mine)
          const mine = (m.feedback ?? []).find(f => f.mine)
          const next = mine?.verdict === verdict
            ? others // tapping my own verdict clears it
            : [...others, { rater: email, verdict, mine: true }]
          return { ...m, feedback: next }
        })
      })
      setMessageFeedback(taskNumber, messageId, verdict)
        .then(res => {
          setMessages(prev =>
            prev.map(m => (String(m.id) === messageId ? { ...m, feedback: res.feedback } : m)),
          )
        })
        .catch(() => {
          if (reverted) setMessages(reverted)
        })
    },
    [taskNumber, me],
  )

  // Neo's real-time presence, shown in the sticky header so it's legible at
  // any scroll position: actively working → Thinking; reachable+idle → Online;
  // poll can't reach the server → Offline.
  // Only "thinking" when there's actually a turn in progress. A brand-new
  // empty thread reports is_live from the server but has no conversation yet —
  // it should read Online/idle, not "Working on it".
  // Collapse re-issued cards: a draft/secret/connect card can be issued more
  // than once (a "fresh button", a respaced body), each time appending a NEW
  // row that shares the SAME draft_id. The send path updates the NEWEST row in
  // place (e.g. flips a YouTube card to sent + stamps the watch URL), so the
  // older rows linger as stale duplicates — an unsent "Publish" card next to
  // its published twin, the published one's link missing on the copy the owner
  // happens to look at. Keep only the newest row (highest id) per draft_id so
  // the card reflects its latest state and no ghost duplicate survives.
  const visibleMessages = useMemo(() => {
    // Progress rows are transient live-status, not transcript content. The
    // live "thinking" pill (NeoThinking, fed by page.activity) is the single
    // live indicator on web; rendering the persisted progress rows as bubbles
    // too double-showed the same status (worse after the
    // session daemon started persisting them). Drop them from the bubbles.
    const base = messages.filter(m => m.kind !== 'progress')
    const DEDUP_KINDS = new Set(['draft', 'secret', 'connect'])
    const newestByKey = new Map<string, Msg>()
    const idNum = (m: Msg) => (typeof m.id === 'number' ? m.id : Number(m.id) || 0)
    // Cards retired by a later revision. Revising an email sometimes produces
    // a NEW provider draft, so the two cards for one email don't share a
    // draft_id and the dedupe above can't see the pair — the owner sent one and
    // BOTH rendered as Sent. The server names the replaced ids on the
    // replacement card (`supersedes`) so this drops the stale one without a
    // refetch; `superseded_by` on the row itself covers a fresh page load.
    const superseded = new Set<string>()
    for (const m of base) {
      if (m.kind !== 'draft') continue
      const meta = m.draft_meta as { supersedes?: unknown; superseded_by?: unknown } | undefined
      const list = meta?.supersedes
      if (Array.isArray(list)) for (const id of list) superseded.add(String(id))
      if (meta?.superseded_by && m.draft_id) superseded.add(String(m.draft_id))
    }
    for (const m of base) {
      if (!DEDUP_KINDS.has(m.kind) || !m.draft_id) continue
      const key = `${m.kind}:${m.draft_id}`
      const cur = newestByKey.get(key)
      if (!cur || idNum(m) > idNum(cur)) newestByKey.set(key, m)
    }
    const kept = (newestByKey.size === 0 && superseded.size === 0) ? base : base.filter(m => {
      if (!DEDUP_KINDS.has(m.kind) || !m.draft_id) return true
      if (m.kind === 'draft' && superseded.has(String(m.draft_id))) return false
      return newestByKey.get(`${m.kind}:${m.draft_id}`) === m
    })
    return pinRepliesUnderSource(kept)
  }, [messages])


  const hasActivity = messages.length > 0 || pending.length > 0
  // HYSTERESIS (the owner's screen recording): isLive comes off each
  // poll, and a single false reading mid-run unmounted the thinking
  // indicator — the page shrank ~150px ("view jumps up"), then grew back on
  // the next poll. Sticky-live turns ON instantly, turns OFF only after
  // 8s of sustained not-live — or immediately when Neo's reply lands.
  const [liveSticky, setLiveSticky] = useState(false)
  const liveOffTimer = useRef<number | null>(null)
  useEffect(() => {
    if (isLive) {
      if (liveOffTimer.current) {
        window.clearTimeout(liveOffTimer.current)
        liveOffTimer.current = null
      }
      setLiveSticky(true)
      return
    }
    if (!liveOffTimer.current) {
      liveOffTimer.current = window.setTimeout(() => {
        liveOffTimer.current = null
        setLiveSticky(false)
      }, 8000)
    }
    return () => {
      if (liveOffTimer.current) {
        window.clearTimeout(liveOffTimer.current)
        liveOffTimer.current = null
      }
    }
  }, [isLive])
  // The answer arriving ends the indicator NOW (no 8s of stale spinner).
  const lastNeoMsgId = (() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      const m = messages[i]
      // A reminder row is NOT Neo's answer — it's the ping that starts
      // the turn. Counting it here killed the working indicator at the
      // exact moment Neo began working on it.
      if (m && !isOwnerMsg(m) && !m.is_reminder && m.kind === 'message') return m.id
    }
    return null
  })()
  const prevNeoIdRef = useRef<typeof lastNeoMsgId>(lastNeoMsgId)
  useEffect(() => {
    const prev = prevNeoIdRef.current
    prevNeoIdRef.current = lastNeoMsgId
    // Only a NEW reply (id changed) ends the indicator early. Matching on
    // mere existence fired on every poll (threads always contain an old echo
    // message) and made the 8s hysteresis dead code — the flicker survived.
    if (lastNeoMsgId != null && lastNeoMsgId !== prev && !isLive) setLiveSticky(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lastNeoMsgId, isLive])
  const showThinking = liveSticky && hasActivity
  const liveState: LiveState = showThinking ? 'thinking' : connected ? 'online' : 'offline'
  // Anchor the response timer to the latest message's time (when the current
  // turn began). Survives reloads — a run already 10 min deep still reads 10:xx.
  const turnStartedAt = (() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      const t = messages[i]?.created_at
      if (t) return t
    }
    return undefined
  })()

  // Everything hands-free can read, in thread order. Recomputed whenever the
  // message list changes, which is also how a reply that lands mid-session
  // gets picked up and read without being asked.
  // Cross-thread hands-free (hooks/useVoiceThreads): voice switching, plus
  // the arrival line and other threads' alerts appended AFTER this thread's
  // own items, so the provider's floor rule decides when they're heard.
  const voiceThreads = useVoiceThreads(Number(taskNumber))
  const threadItems = useMemo(() => speakableItems(messages), [messages])
  const speakables = useMemo(
    () => (voiceThreads.extraItems.length ? [...threadItems, ...voiceThreads.extraItems] : threadItems),
    [threadItems, voiceThreads.extraItems],
  )
  const voiceCards = useMemo(() => openCards(messages), [messages])
  // Cards that move you to another thread (ThreadCard's Go button, the
  // navigation card's auto-click) go through the voice switch path.
  const threadNav = useMemo<ThreadNav>(
    () => ({ go: voiceThreads.go, autoNav: voiceThreads.autoNav, cancelAutoNav: voiceThreads.cancelAutoNav }),
    [voiceThreads.go, voiceThreads.autoNav, voiceThreads.cancelAutoNav],
  )
  // Saying "send" goes through the SAME send path as the composer, so a spoken
  // message is in every way an ordinary one (optimistic bubble, retry, routing).
  // A hands-free session IS a call (see hooks/useCallSession). The send below
  // is the ordinary composer send — the call is told which row it produced,
  // rather than owning a send path of its own.
  const call = useCallSession(taskNumber)
  // Hands-free on/off also switches the poll cadence (fast pickup, P2).
  const { onSessionStart: callStart, onSessionEnd: callEnd } = call
  const onHandsFreeStart = useCallback(() => {
    handsFreeActiveRef.current = true
    pollKickRef.current?.()
    callStart()
  }, [callStart])
  const onHandsFreeEnd = useCallback(() => {
    handsFreeActiveRef.current = false
    pollKickRef.current?.()
    callEnd()
  }, [callEnd])
  const handsFreeSend = useCallback(
    async (text: string, meta?: { asrMs?: number }) => {
      const messageId = await handleSend(text)
      if (messageId != null) call.noteTurn(messageId, meta?.asrMs)
    },
    [handleSend, call],
  )

  // Can't be opened: show ONLY the gate (no header, status, model, star,
  // participants, messages or composer). After every hook, so the hook order
  // never changes between a gated and an open render.
  if (gate) {
    return <TaskGateScreen gate={gate} taskNumber={taskNumber ?? ''} embedded={embedded} />
  }

  return (
    <HandsFreeProvider
      items={speakables}
      onSend={handsFreeSend}
      onSessionStart={onHandsFreeStart}
      onSessionEnd={onHandsFreeEnd}
      onReplyHeard={call.onReplyHeard}
      cards={voiceCards}
      onCardAction={draftId => handleSendDraft(draftId, {
        shown: asShown(messages.find(m => m.kind === 'draft' && m.draft_id === draftId)?.draft_meta),
      })}
      onVoiceCommand={voiceThreads.onVoiceCommand}
      onNavAnswer={voiceThreads.onNavAnswer}
      onVoiceIntent={voiceThreads.onVoiceIntent}
      taskNumber={Number(taskNumber)}
    >
    <ThreadNavContext.Provider value={threadNav}>
    {/* COMPOSER OUTSIDE THE SCROLLER so the text input stays
        in place. The
        composer used to be a sticky child of the thread's scroller, and iOS's
        rubber-band moves sticky children with the bounce: dragging past the
        end of a thread carried the composer up the screen. It is now an
        overlay SIBLING of the scroller, so the thread can bounce freely and
        the composer never moves. A spacer at the end of the thread (sized to
        the composer) keeps the last message clear of it. */}
    <div className={clsx('relative flex flex-col', embedded && 'h-full')}>
    <div
      ref={scrollerRef}
      className={clsx(
        // `isolate` is load-bearing: it makes the scroller a stacking
        // context, so the road's -z-10 paints above the scroller's OPAQUE
        // ocean-topo background instead of escaping behind it (where it was
        // invisible: "not seeing a rainbow road").
        'thread-glass isolate relative flex flex-col overflow-y-auto overscroll-contain text-ink',
        !sharedBackdrop && 'ocean-topo',
        embedded ? 'h-full' : 'glass-under-tabs',
      )}
    >
      {/* RAINBOW ROAD: while the thread is in hands-free
          self-driving, a translucent rainbow gradient rolls like a road
          between the page background and the messages. The wrapper is a
          sticky, zero-height, negative-z layer: sticky pins it to the
          viewport while messages scroll; -z paints it above the scroller's
          own ocean-topo background but below every bubble. */}
      {/* SOFT COLOUR GLOWS: the Apps/Home glows at about half strength.
          Same sticky zero-height -z layer as the rainbow road below, so the
          glows stay put while messages scroll and never spill into the task
          list lane (a FIXED child would paint over it in split view). */}
      {!sharedBackdrop && (
        <div aria-hidden data-thread-glows="" className="pointer-events-none sticky top-0 -z-10 h-0">
          <div className="apps-aurora aurora-soft relative h-screen w-full overflow-hidden">
            <span /><span /><span />
          </div>
        </div>
      )}
      {bot.backdrop}
      {task?.self_driving_mode === 'auto' && rainbowRoad && (
        <div aria-hidden className="pointer-events-none sticky top-0 -z-10 h-0">
          <div className="h-screen w-full overflow-hidden">
            <div className="rainbow-road-ribbon" />
          </div>
        </div>
      )}
      {/* Pinned glass title bar (iOS-style). The scroller extends UP under the
          tab strip (.glass-under-tabs) so scrolled messages paint in the strip's
          band and show through its backdrop-blur — the strip is finally real
          glass. This header pins flush below the strip (.sticky-below-tabs);
          title stays put + readable (strong tint + blur). */}
      <div
        ref={headerWrapRef}
        data-hdr-wrap=""
        // TYPING, THEN A HEADER CONTROL, e.g. changing the model
        // before submitting. A tap moves focus off the composer, the
        // keyboard drops, and the whole layout jumps back to full height.
        // While the keyboard is up, swallow the mousedown's focus move on any
        // non-field target: the tap still clicks (model menu, headset, wheel,
        // star), the composer keeps focus, the keyboard stays. Fields inside
        // the header's popovers (autopilot minutes, prompt) still take focus.
        onMouseDown={e => {
          if (document.documentElement.dataset.vpKeyboard !== '1') return
          const t = e.target as HTMLElement
          if (t.closest('input, textarea, select, label, [contenteditable="true"]')) return
          e.preventDefault()
        }}
        // ONE glass slab (Avery picked variant 5 of the combos
        // grid): the blur lives HERE, on the wrapper, and the header + the
        // sharing row inside are tint-only. Two separately-blurred panes left
        // a seam where scrolled text ghosted through readably; one pane has
        // no seam. The header half carries a denser tint (.glass-slab-top)
        // so it reads as darker frost above the sharing row.
        className={clsx('glass-bar glass-frost sticky z-30 shrink-0', embedded ? 'top-0' : 'sticky-below-tabs')}
      >
        {/* Page-state rule at the header's top edge (the old static stripe's
            spot): grey at rest, brand stripe in motion ONLY while this
            thread's data is being fetched — never a thinking indicator. */}
        <RainbowRule active={fetching} />
        {!embedded && lane && (
          <button
            type="button"
            onClick={lane.toggle}
            aria-label={lane.open ? 'Hide task list' : 'Show task list'}
            title={lane.open ? 'Hide task list' : 'Show task list'}
            data-lane-toggle=""
            className={clsx('absolute left-2 top-1/2 z-20 -translate-y-1/2 rounded-pill p-1.5 text-ink-soft hover:bg-bubble focus:outline-none focus-visible:ring-2 focus-visible:ring-blue sm:left-3', bot.header && '!top-[4.5rem]')}
          >
            <SidebarSimple size={18} weight={lane.open ? 'fill' : 'bold'} />
          </button>
        )}
        {/* Split view keeps BOTH controls: the sidebar
            toggle on the left, close-this-chat (back to the full task list)
            in the header's top-right corner. */}
        {!embedded && lane && (
          <Link
            to="/tasks"
            aria-label="Close chat"
            title="Close chat"
            data-close-chat=""
            className="absolute right-2 top-2 z-20 rounded-pill p-1.5 text-ink-soft hover:bg-bubble focus:outline-none focus-visible:ring-2 focus-visible:ring-blue sm:right-3 sm:top-3"
          >
            <X size={18} weight="bold" />
          </Link>
        )}
        {!embedded && !lane && (
          <Link
            to="/tasks"
            aria-label="Back to tasks"
            className={clsx('absolute left-2 top-1/2 z-20 -translate-y-1/2 rounded-pill p-1.5 text-ink-soft hover:bg-bubble focus:outline-none focus-visible:ring-2 focus-visible:ring-blue sm:left-3', bot.header && '!top-[4.5rem]')}
          >
            <CaretLeft size={18} weight="bold" />
          </Link>
        )}
        <TaskHeader
          taskNumber={task?.task_number ?? Number(taskNumber)}
          title={task?.title ?? (loading ? 'Loading…' : `Task #${taskNumber}`)}
          status={normalizeStatus(task?.status)}
          source={headerSource(task)}
          live={liveState}
          iconUrl={task?.icon_url}
          iconText={messages.slice(0, 40).map(m => m.body ?? '').join(' ')}
          summary={task?.summary}
          tools={task?.tools}
          model={task?.model ?? ''}
          runtime={task?.runtime ?? ''}
          starred={Boolean(task?.starred)}
          compact={bot.info?.role === 'home'}
          costUsd={task?.cost_usd ?? 0}
          costTurns={task?.cost_turns ?? 0}
          selfDriving={Boolean(task?.self_driving)}
          selfDrivingMode={task?.self_driving_mode ?? null}
          selfDrivingSuspended={Boolean(task?.self_driving_suspended)}
          autopilot={{
            minutes: task?.self_driving_mins ?? 2,
            max_streak: task?.self_driving_max_streak ?? 0,
            on_seat: Boolean(task?.self_driving_on_seat),
            resume: task?.self_driving_resume ?? true,
            persona: (task?.self_driving_persona || 'steady') as AutopilotPersona,
            prompt: task?.self_driving_prompt ?? '',
            prompt_edited: Boolean(task?.self_driving_prompt_edited),
            auto_commit: Boolean(task?.self_driving_auto_commit),
          }}
          onGenerateAutopilotPrompt={async persona => {
            if (!taskNumber) return ''
            const r = await generateAutopilotPrompt(Number(taskNumber), persona)
            return r.prompt ?? ''
          }}
          onToggleSelfDriving={async (enabled, mode, settings) => {
            if (!taskNumber) return
            // Optimistic here too, so the wheel fills the instant it is
            // tapped; the header's own optimistic state covers the gap, and
            // this keeps the task object honest for the next render.
            const prev = task
            setTask(t => (t ? {
              ...t, self_driving: enabled,
              self_driving_mode: enabled ? (mode ?? 'drafts') : null,
              // Arming is a press, and a press means they are at the keyboard:
              // the server clears the off-seat pause on the same call, so the
              // wheel must not keep painting the paused state meanwhile.
              self_driving_suspended: enabled ? false : t.self_driving_suspended,
              ...(settings ? {
                self_driving_mins: settings.minutes ?? t.self_driving_mins,
                self_driving_max_streak: settings.max_streak ?? t.self_driving_max_streak,
                self_driving_on_seat: settings.on_seat ?? t.self_driving_on_seat,
                self_driving_resume: settings.resume ?? t.self_driving_resume,
                self_driving_persona: settings.persona ?? t.self_driving_persona,
                self_driving_prompt: settings.prompt ?? t.self_driving_prompt,
                self_driving_prompt_edited:
                  settings.prompt_edited ?? t.self_driving_prompt_edited,
                self_driving_auto_commit:
                  settings.auto_commit ?? t.self_driving_auto_commit,
              } : {}),
            } : t))
            try {
              await setSelfDriving(Number(taskNumber), enabled, settings?.minutes,
                                   mode, settings)
            } catch (e) {
              setTask(t => (t ? { ...t, ...prev } : t))
              throw e
            }
          }}
          onChangeModel={async id => {
            if (!taskNumber) return
            const prev = task?.model ?? ''
            setTask(t => (t ? { ...t, model: id } : t))
            try {
              await setTaskModel(Number(taskNumber), id)
            } catch {
              setTask(t => (t ? { ...t, model: prev } : t))
            }
          }}
          onChangeRuntime={async rt => {
            if (!taskNumber) return
            const prev = task?.runtime ?? ''
            setTask(t => (t ? { ...t, runtime: rt } : t))
            try {
              await setTaskRuntime(Number(taskNumber), rt)
            } catch {
              setTask(t => (t ? { ...t, runtime: prev } : t))
            }
          }}
          onToggleStar={async () => {
            if (!taskNumber) return
            const prev = Boolean(task?.starred)
            const next = !prev
            setTask(t => (t ? { ...t, starred: next } : t))
            try {
              await setTaskStarred(Number(taskNumber), next)
            } catch {
              setTask(t => (t ? { ...t, starred: prev } : t))
            }
          }}
          onPhoenixed={n => navigate(`/tasks/${n}`)}
          expand={embedded ? onExpandAndRun : undefined}
          autoRun={autoRun}
          onAutoRan={clearAutoRun}
          onEditSummary={async () => {
            if (!taskNumber) return
            const next = window.prompt('Edit summary', task?.summary || '')
            if (next == null) return
            const trimmed = next.trim()
            try {
              await updateTaskSummary(taskNumber, trimmed)
              setTask(t => (t ? { ...t, summary: trimmed, summary_locked: true } : t))
            } catch {
              /* ignore */
            }
          }}
          onRenameTitle={async next => {
            if (!taskNumber) return
            const prev = task?.title
            // Optimistic: show the new name immediately, roll back on failure.
            setTask(t => (t ? { ...t, title: next } : t))
            try {
              await renameTaskTitle(taskNumber, next)
            } catch {
              setTask(t => (t && prev != null ? { ...t, title: prev } : t))
            }
          }}
        />
        {bot.header}
        {/* Channels + participants: glass, same material as the header above
            and the composer below. It was solid from
            earlier because, as glass, a 2-3 row wrapped chip block let
            scrolled text ghost through on iPad; the row is now ONE line that
            never wraps (overflow collapses into "+N"), which is what made
            that band tall enough to read through. */}
        {taskNumber && (
          <div data-hdr-chips="" className="border-b border-line px-4 py-1.5 sm:px-8">
            {/* flex-nowrap: this row used to wrap to 2-3
                lines once a thread had several channels + participants. Each
                side's own "+N" overflow chip (ConnectedChannels, ParticipantsRow
                VISIBLE_MAX) already bounds how many chips render, but nowrap
                alone isn't enough: on a narrow phone the two together can
                still be wider than the screen, which just pushes the "+N"
                chip off the right edge instead of wrapping it — same bug,
                invisible instead of ugly. So ConnectedChannels (the less
                critical half: who it's synced to, not who can read it) gets
                its own scrollable lane and yields space first; ParticipantsRow
                is shrink-0 so its "+N" chip is ALWAYS on screen. */}
            <div className="mx-auto flex max-w-[50rem] flex-nowrap items-center gap-x-2 sm:gap-x-4">
              <div className="min-w-0 overflow-x-auto">
                <ConnectedChannels taskNumber={taskNumber} />
              </div>
              <ParticipantsRow taskNumber={taskNumber} />
              <CopyTaskLinkButton taskNumber={taskNumber} />
            </div>
          </div>
        )}
      </div>

      {/* Single scroll container: the header (sticky top) + composer (sticky
          bottom) live INSIDE it, so message content scrolls BEHIND both bars —
          that overlap is what makes their frosted glass actually show (a flex
          column of non-overlapping siblings gave backdrop-blur nothing to
          blur). flex-1 on THIS wrapper is what pushes the composer flush to
          the true bottom when there's too little content to scroll (a new/
          empty thread) — without it, sticky has nothing to stick against and
          the composer just sits in normal flow right after the header
          (it should not float near the top).
          Deliberately NOT min-h-0: that removes the flex item's default
          min-height:auto floor (= its content's natural height), which let
          flex-shrink squeeze this wrapper SMALLER than its messages once a
          thread had enough to overflow — the messages then painted past the
          wrapper's shrunk box (overflow:visible, no nested scroller) and
          visually overlapped the composer instead of pushing it below them.
          Caught in mock before shipping: composer's bottom
          edge tracked scrollTop 1:1 instead of staying pinned. flex-1 alone
          still grows this wrapper to fill leftover space in the short case;
          it just can't be shrunk below its own content in the long case. */}
      {bot.panel}
      <BotBubbleMarks info={bot.info} messages={visibleMessages} />
      <div className={clsx('flex flex-1 flex-col', bot.hideChat && 'hidden')}>
      {error ? (
          <div className="mx-auto flex max-w-[50rem] flex-col items-center gap-3 px-4 py-24 text-center sm:px-8">
            <p className="text-[17px] font-medium text-ink">Couldn't load this task</p>
            <p className="max-w-[28rem] text-[14px] text-ink-soft">{error}</p>
            <Link
              to="/tasks"
              className="rounded-pill bg-ink px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-canvas hover:brightness-110"
            >
              Back to tasks
            </Link>
          </div>
        ) : loading ? (
          <div className="mx-auto flex w-full max-w-[50rem] flex-col gap-6 py-6">
            <div className="px-4 sm:px-8">
              <div className="h-16 max-w-[36rem] animate-pulse rounded-card bg-line/60" />
            </div>
            <div className="px-4 sm:px-8">
              <div className="ml-12 h-24 max-w-[40rem] animate-pulse rounded-card bg-line/40" />
            </div>
          </div>
        ) : (
          <div ref={threadColRef} className="mx-auto flex w-full max-w-[50rem] flex-col gap-6 py-6">
            {/* Scroll-back affordance: a quiet one-liner while an older page
                loads, so reaching the top never looks like the thread ends. */}
            {loadingOlder && (
              <div className="px-4 text-center text-[12px] text-ink-muted sm:px-8">
                Loading earlier messages…
              </div>
            )}
            <MessageList
              taskNumber={taskNumber!}
              messages={bot.rewrite(visibleMessages)}
              onSendDraft={handleSendDraft}
              onDiscardDraft={handleDiscardDraft}
              onConfirmAction={handleConfirmAction}
              onDismissAction={handleDismissAction}
              onToggleReaction={handleToggleReaction}
              onSetFeedback={handleSetFeedback}
              onEditMessage={handleEditMessage}
              currentUser={currentUser}
            />
            {pending.map(p => (
              <div key={p.id} className={p.state === 'sending' ? 'opacity-70' : undefined}>
                <UserMessage person={currentUser} time={p.state === 'sending' ? 'sending…' : ''}>
                  {p.body}
                </UserMessage>
                {p.state === 'failed' && (
                  <div className="mb-2 flex justify-end pr-14">
                    {/* One pill, two actions: the body retries, the × discards.
                        A failed send lives only in local state (it never reached
                        the server), so discarding is just dropping it here. */}
                    <div className="inline-flex items-stretch overflow-hidden rounded-pill bg-red-50 text-2xs font-semibold text-red-600 ring-1 ring-red-200">
                      <button
                        type="button"
                        onClick={() => {
                          setPending(prev => prev.filter(x => x.id !== p.id))
                          setSendError(null)
                          if (p.retry) {
                            void handleSend(p.retry.text, p.retry.files, p.retry.opts)
                          }
                        }}
                        className="py-1 pl-3 pr-2 hover:bg-red-100"
                      >
                        ⚠️ Not sent — tap to retry
                      </button>
                      <button
                        type="button"
                        aria-label="Discard unsent message"
                        title="Discard"
                        onClick={() => {
                          setPending(prev => prev.filter(x => x.id !== p.id))
                          setSendError(null)
                        }}
                        className="flex items-center border-l border-red-200 px-2.5 text-[13px] leading-none hover:bg-red-100"
                      >
                        ×
                      </button>
                    </div>
                  </div>
                )}
              </div>
            ))}
            {showThinking && (
              <NeoThinking
                verb="Working on it"
                startedAt={turnStartedAt}
                activity={activity}
                onStop={handleStop}
                stopping={stopping}
              />
            )}
            <div ref={scrollAnchorRef} />
          </div>
        )}
      </div>
      <div aria-hidden className="shrink-0" style={{ height: composerH }} />
    </div>

      <div ref={composerWrapRef} data-composer-dock className="absolute inset-x-0 bottom-0 z-20">
        {newBelow && (
          <div className="pointer-events-none mx-auto flex max-w-[50rem] justify-center px-4 pb-2">
            <AccentButton accent="echo" uppercase className="pointer-events-auto px-4 shadow-lift" onClick={() => { setNewBelow(false); jumpToBottom() }}>
              New messages ↓
            </AccentButton>
          </div>
        )}
        {routePrompt && (
          <div className="mx-auto max-w-[50rem] px-4 pb-2 sm:px-8">
            <div className="rounded-card border border-line bg-bubble/60 p-3 text-sm">
              <p className="mb-2 text-ink-soft">
                This looks like it continues an existing thread. Pick up there,
                or start a new one?
              </p>
              <div className="flex flex-wrap gap-2">
                {routePrompt.candidates.map(c => (
                  <AccentButton accent="echo" weight="medium" hover="none" className="text-xs hover:opacity-90" key={c.task_number}
                    onClick={() => continueInThread(c.task_number, routePrompt.text)}>
                    Continue #{c.task_number} · {c.title || 'thread'}
                  </AccentButton>
                ))}
                <button
                  type="button"
                  onClick={() => keepHere(routePrompt.text)}
                  className="rounded-pill border border-line px-3 py-1.5 text-xs font-medium text-ink-soft hover:bg-bubble"
                >
                  Start new here
                </button>
              </div>
            </div>
          </div>
        )}
        {roomNote && (
          <div className="mx-auto max-w-[50rem] px-4 pb-2 sm:px-8">
            <p className="rounded-card border border-line bg-paper p-3 text-sm text-ink" role="status">
              {roomNote}
            </p>
          </div>
        )}
        {sendError && (
          <div className="mx-auto max-w-[50rem] px-4 pb-2 sm:px-8">
            <div className="flex items-start gap-2 rounded-card border border-red-200 bg-red-50 p-3 text-sm text-red-700">
              <span className="flex-1">{sendError}</span>
              <button
                type="button"
                onClick={() => setSendError(null)}
                className="shrink-0 font-medium text-red-500 hover:text-red-700"
                aria-label="Dismiss"
              >
                ✕
              </button>
            </div>
          </div>
        )}
        <CallAutoStart />
        <VoiceThreadBridge
          taskNumber={Number(taskNumber)}
          ready={!loading}
          addItems={voiceThreads.addItems}
          loadTasks={voiceThreads.loadTasks}
          messages={messages}
          autoNav={voiceThreads.autoNav}
          setAutoNav={voiceThreads.setAutoNav}
        />
        <SwitchedFromLink from={voiceThreads.from} go={voiceThreads.go} />
        <JumpAskCard card={voiceThreads.jumpCard} taskNumber={Number(taskNumber)} />
        {bot.hideChat && <RecordingNoticeWithoutChat />}
        <div className={bot.hideChat ? 'hidden' : 'contents'}>
        <Composer
          placeholder={`Reply, refine, or ask ${assistantName()} something else…`}
          onSend={handleSend}
          disabled={loading || !!error}
          persistKey={taskNumber != null ? `task-${taskNumber}` : undefined}
          taskNumber={taskNumber}
        />
        </div>
      </div>
    </div>
    </ThreadNavContext.Provider>
    </HandsFreeProvider>
  )
}

/** A pending (optimistic) user bubble awaiting the server's own copy. */
type Pending = {
  id: string
  body: string
  serverId?: number
  /** 'sending' until the POST resolves; 'failed' keeps the bubble visible
   *  with a retry affordance — a dead upload must never look sent (on a weak
   *  connection an upload can hang forever). */
  state?: 'sending' | 'failed'
  /** What to resend on tap-to-retry (files kept by reference). */
  retry?: { text: string; files?: File[]; opts?: { forceNew?: boolean } }
}

/** True once the server's copy of an optimistic bubble has landed in `list`.
 *  Primary match is by SERVER ID (postMessage returns the row id) — robust even
 *  when the server rewrites the body (e.g. a file attachment becomes "the owner
 *  attached 1 file to this message…", which never equals the optimistic text and
 *  used to strand the bubble below Neo's reply). Body match stays as a fallback
 *  for any path where the id wasn't captured. */
function pendingConfirmed(p: Pending, list: Msg[]): boolean {
  if (p.serverId != null && list.some(m => Number(m.id) === p.serverId)) return true
  return list.some(m => isOwnerMsg(m) && (m.body ?? '').trim() === p.body.trim())
}

/** Merge incoming messages into the current list, de-duplicating by id and
 *  preserving order. Incoming messages with an existing id replace the old
 *  copy (so a draft flipping to confirmed/sent updates in place). */
function mergeMessages(prev: Msg[], incoming: Msg[]): Msg[] {
  const byId = new Map<string, Msg>()
  for (const m of prev) byId.set(String(m.id), m)
  for (const m of incoming) byId.set(String(m.id), m)
  // Preserve original order: existing first (in place), then any genuinely
  // new ids in incoming order.
  const seen = new Set<string>()
  const out: Msg[] = []
  for (const m of prev) {
    const id = String(m.id)
    if (seen.has(id)) continue
    seen.add(id)
    out.push(byId.get(id)!)
  }
  for (const m of incoming) {
    const id = String(m.id)
    if (seen.has(id)) continue
    seen.add(id)
    out.push(byId.get(id)!)
  }
  return out
}
