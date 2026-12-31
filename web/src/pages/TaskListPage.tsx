import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { neoLinkProps } from '../components/LinkLongPress'
import { forgetLogin } from '../lib/loginHint'
import { useParams, useNavigate, useSearchParams } from 'react-router-dom'
import clsx from 'clsx'
import { CaretRight, ChatCircle, CurrencyDollar, Plus, SteeringWheel, X, PhoneCall, Star, Sparkle, Rows, Robot } from '@phosphor-icons/react'
import { useBotTaskIndex } from './bots/useBotTaskIndex'
import { BotRowBadge } from './bots/BotRowBadge'
import { useThinTaskList } from '../lib/thinTaskList'
import { useHideBotTasks } from '../lib/hideBotTasks'
import { isBotWorker } from '../lib/hideBotTasks'
import { NeoAvatar } from '../components/Avatar'
import { DictationSearchInput } from '../components/DictationSearchInput'
import { useStartNeoTask } from './home/shared'
import { showAskNeo, askNeoSearchPrompt } from '../lib/searchAskNeo'
import { SwipeableRow } from '../components/SwipeableRow'
import { useRefreshHandler } from '../lib/refresh'
import { resolveTap } from '../lib/tapResolve'
import { createPaintTracker } from '../lib/paintedOrder'
import { ScheduledList } from '../components/ScheduledList'
import {
  getTasks, createTask, getMe, deleteTask, archiveTask, restoreTask, purgeTask,
  bulkLifecycle, lifecycleNote, searchTasks, getTask, startCall, setTaskStarred,
  type TaskSummary, type Me, type ThreadLifecycle, type LifecycleAction,
} from '../lib/api'
import { claimAudioGesture } from '../lib/audioUnlock'
import { clearPaintCache } from '../lib/paintCache'
import { getCached, setCached } from '../lib/swr'
import { normalizeStatus, fmtRelative } from '../lib/live'
import { fmtUSD, useShowThreadCost } from '../lib/money'
import { taskIcon, taskCategory, type TaskCategory } from '../lib/taskIcon'
import { ToolsUsed } from '../components/ToolsUsed'
import { SharedWithChip, rowShares } from '../components/SharedWithChip'
import { StatusCycler } from '../components/StatusCycler'
import { TopBar, TOP_BAR_PRIMARY_PILL, TOP_BAR_SECONDARY_PILL } from '../components/TopBar'

/** Small status dot color by normalized status (non-interactive — the row is
 *  a navigation link, so we don't nest the clickable StatusCycler inside it). */
const STATUS_DOT: Record<string, string> = {
  pending: 'bg-orange',
  idle: 'bg-ink-muted',
  done: 'bg-green',
}

/** Source/surface label → pill colors, mirroring the mock's SOURCE_META. */
const SURFACE_STYLE: Record<string, { color: string; bg: string }> = {
  echo:     { color: 'text-ink',    bg: 'bg-bubble' },
  vulcan:   { color: 'text-ink',    bg: 'bg-bubble' },
  slack:    { color: 'text-purple-deep', bg: 'bg-purple-soft' },
  teams:    { color: 'text-purple-deep', bg: 'bg-purple-soft' },
  clickup:  { color: 'text-pink',   bg: 'bg-pink-soft' },
  calendar: { color: 'text-blue-deep',   bg: 'bg-blue-soft' },
  email:    { color: 'text-blue-deep',   bg: 'bg-blue-soft' },
  readai:   { color: 'text-green-deep',  bg: 'bg-green-soft' },
  voice:    { color: 'text-orange-deep', bg: 'bg-orange-soft' },
}

function surfaceStyle(key: string) {
  return SURFACE_STYLE[key.toLowerCase()] ?? { color: 'text-ink-soft', bg: 'bg-bubble' }
}

/** 'relevance' is search-only: it means "leave the ranked order alone", so it
 *  never appears in the root list's options (there is nothing to rank there). */
type SortKey = 'relevance' | 'recent' | 'oldest' | 'status' | 'messages' | 'cost'

/** `needsCost` options only exist for someone who turned the spend badge on
 *  (Settings -> Threads) — sorting by a number you can't see is a riddle. */
const SORT_OPTIONS: { key: SortKey; label: string; needsCost?: boolean }[] = [
  { key: 'recent', label: 'Newest' },
  { key: 'oldest', label: 'Oldest' },
  { key: 'status', label: 'Status' },
  { key: 'messages', label: 'Messages' },
  { key: 'cost', label: 'Cost', needsCost: true },
]

const RELEVANCE_OPTION: { key: SortKey; label: string } = { key: 'relevance', label: 'Best match' }

/** The options this viewer may pick from — cost disappears with the badge. */
function sortOptions(showCost: boolean) {
  return SORT_OPTIONS.filter(o => !o.needsCost || showCost)
}

/** Fall back to Newest when the chosen sort isn't available any more: a saved
 *  'cost' outlives the setting that offered it, and turning the badge off has
 *  to take its sort with it rather than silently ordering by a hidden number. */
function effectiveSort(key: SortKey, showCost: boolean): SortKey {
  return key === 'cost' && !showCost ? 'recent' : key
}

// Open work first when sorting by status.
const STATUS_RANK: Record<string, number> = { pending: 0, idle: 1, done: 2 }

// Home stat-tile → task category. The tiles link with `?source=<key>`; we map
// each to the coarse category taskCategory() derives from a task's icon so the
// list shows only rows of that kind. Unknown / absent → no filter (show all).
const SOURCE_FILTERS: Record<string, { category: TaskCategory; label: string }> = {
  drafts: { category: 'drafts', label: 'Drafts' },
  calendar: { category: 'meetings', label: 'Meetings' },
}

// True if an epoch-ms instant falls on the viewer's local calendar day.
/** Thin-row timestamp, Gmail-style: "3:42 PM" today, "Dec 2" this year,
 *  "12/2/25" before that. Accepts epoch seconds or an ISO string. */
export function fmtShort(value: string | number | null | undefined): string {
  if (value == null || value === '') return ''
  const n = typeof value === 'number' ? value : Number(value)
  const ms = Number.isFinite(n) ? n * 1000 : Date.parse(String(value))
  if (!Number.isFinite(ms) || ms <= 0) return ''
  const d = new Date(ms)
  const now = new Date()
  if (d.toDateString() === now.toDateString()) {
    return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
  }
  if (d.getFullYear() === now.getFullYear()) {
    return d.toLocaleDateString([], { month: 'short', day: 'numeric' })
  }
  return d.toLocaleDateString([], { year: '2-digit', month: 'numeric', day: 'numeric' })
}

function isToday(ms: number): boolean {
  const d = new Date(ms)
  const now = new Date()
  return (
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate()
  )
}

// The comparator for every non-relevance sort key, applied WITHIN the starred
// and unstarred groups separately (see sortTasks) so starred tasks pin to the
// top regardless of which of these is active.
function sortByKey(tasks: TaskSummary[], key: SortKey): TaskSummary[] {
  const ts = (t: TaskSummary) => Number(t.last_active_at) || 0
  const spend = (t: TaskSummary) => (typeof t.cost_usd === 'number' && isFinite(t.cost_usd) ? t.cost_usd : 0)
  const msgs = (t: TaskSummary) => (typeof t.msg_count === 'number' ? t.msg_count : 0)
  const arr = [...tasks]
  if (key === 'oldest') {
    arr.sort((a, b) => ts(a) - ts(b))
  } else if (key === 'cost') {
    // Descending: the question this answers is "what is costing me money",
    // so the most expensive thread is the first row. Recency breaks ties,
    // which keeps the long tail of $0 threads in their familiar order.
    arr.sort((a, b) => spend(b) - spend(a) || ts(b) - ts(a))
  } else if (key === 'messages') {
    arr.sort((a, b) => msgs(b) - msgs(a) || ts(b) - ts(a))
  } else if (key === 'status') {
    arr.sort((a, b) => {
      const ra = STATUS_RANK[normalizeStatus(a.status)] ?? 1
      const rb = STATUS_RANK[normalizeStatus(b.status)] ?? 1
      return ra - rb || ts(b) - ts(a)
    })
  } else {
    arr.sort((a, b) => ts(b) - ts(a)) // recent (default)
  }
  return arr
}

function sortTasks(tasks: TaskSummary[], key: SortKey): TaskSummary[] {
  const arr = [...tasks]
  if (key === 'relevance') {
    return arr // search rank — already in the order the server returned, and
                // starring must never touch it (not even the pin below)
  }
  // Starred tasks pin to the top by default: sort each group with the normal
  // comparator, then put starred first. This mirrors the server-side pin in
  // GET /api/tasks so the ordering agrees whichever sort the viewer has picked.
  const starred = sortByKey(arr.filter(t => t.starred), key)
  const rest = sortByKey(arr.filter(t => !t.starred), key)
  return [...starred, ...rest]
}

/** `inLane`: rendered as the left lane of TaskDetailShell (a task is open on a
 *  wide screen). The lane is only 24rem wide, so the page's Call / New pills
 *  landed on top of the Home · Tasks · Apps tabs (Avery: "these
 *  buttons probably shouldn't be here for new and call on a task detail
 *  page"). Starting a new conversation or a call belongs to the Tasks page,
 *  not to the side list of an open thread. */
/** How long a tap on New waits for POST /api/tasks before giving up so the
 *  next tap works (a promotion restart can hold the request until nginx's
 *  own timeout). */
const NEW_TASK_TIMEOUT_MS = 15_000

export function TaskListPage({
  inLane = false,
}: {
  /** The lane has NO hide button of its own: the thread header's sidebar
   *  toggle is the one control (Avery: "we don't need two collapse
   *  buttons"), because it can bring the lane back and a lane button can't. */
  inLane?: boolean
} = {}) {
  // Seed from the SWR cache so back-to-list renders INSTANTLY (no skeleton, no
  // refetch wait); the effect below revalidates in the background.
  const [tasks, setTasks] = useState<TaskSummary[] | null>(
    () => getCached<TaskSummary[]>('tasks') ?? null,
  )
  // Card logos load from /api/logo/{domain}; on a miss fall back to the emoji.
  const [iconFailed, setIconFailed] = useState<Set<number>>(new Set())
  // Per-thread spend chips are opt-in (Settings -> Threads), so a list of
  // forty rows isn't forty dollar figures unless this person asked for them.
  const showCost = useShowThreadCost()
  // Thin mode: one Gmail-height line per thread, per person.
  const [thin, setThin] = useThinTaskList()
  // Hide bot WORKER threads from the ROOT list only, per person;
  // a bot's home (parent) thread always stays, and a search still finds
  // everything (Avery: "only hide the bot workers, keep the bot
  // parent threads").
  const [hideBots, setHideBots] = useHideBotTasks()
  const [error, setError] = useState<string | null>(null)
  const [me, setMe] = useState<Me | null>(null)
  const [query, setQuery] = useState('')
  const [searchResults, setSearchResults] = useState<number[] | null>(null)
  const [searching, setSearching] = useState(false)
  const [sort, setSort] = useState<SortKey>(() => {
    const saved = (typeof localStorage !== 'undefined' && localStorage.getItem('echo-task-sort')) as SortKey | null
    return saved && SORT_OPTIONS.some(o => o.key === saved) ? saved : 'recent'
  })
  // A search has its own order, defaulting to the rank the server returned.
  // Kept apart from the root list's saved preference so re-sorting one set of
  // results doesn't silently re-order the whole list when you clear the box.
  const [searchSort, setSearchSort] = useState<SortKey>('relevance')
  // What each list is ACTUALLY ordered by right now, after the cost guard.
  const listSort = effectiveSort(sort, showCost)
  const resultSort = effectiveSort(searchSort, showCost)

  // Row order model (the owner's spec): refreshes DO reorder, but the
  // reorder is applied only in a pointer-quiet window — never between your
  // aim and your tap — so a tap always opens the row you SAW. While a fresh
  // order is waiting to apply, the rainbow rule keeps running (the refresh
  // isn't "done" until the redraw lands).
  const orderRef = useRef<number[] | null>(null)
  const [pendingOrder, setPendingOrder] = useState<number[] | null>(null)
  const [, setOrderTick] = useState(0)
  const pointerDownRef = useRef(false)
  // Init to NOW, not 0: on a nav-back remount the ref is fresh, and a 0 made
  // the quiet-gate trivially open — the first fetch (1–3s after mount, i.e.
  // exactly while you're re-aiming at a row) applied its reorder instantly.
  // That was the owner's "click A, C opens" race (reported twice).
  const lastPointerRef = useRef(Date.now())
  // What you see is what you get: track the rows as actually DRAWN, so a tap
  // that landed while the old order was still on screen opens the row that
  // was drawn there, even if the new order is already in the DOM
  // (iPhone nav-back). See lib/paintedOrder.ts.
  const paintRef = useRef<ReturnType<typeof createPaintTracker> | null>(null)
  if (!paintRef.current) paintRef.current = createPaintTracker()
  useEffect(() => {
    const down = () => { pointerDownRef.current = true; lastPointerRef.current = Date.now() }
    const up = () => { pointerDownRef.current = false; lastPointerRef.current = Date.now() }
    const mark = () => { lastPointerRef.current = Date.now() }
    window.addEventListener('pointerdown', down, true)
    window.addEventListener('pointerup', up, true)
    window.addEventListener('touchstart', down, true)
    window.addEventListener('touchend', up, true)
    window.addEventListener('scroll', mark, true)
    return () => {
      window.removeEventListener('pointerdown', down, true)
      window.removeEventListener('pointerup', up, true)
      window.removeEventListener('touchstart', down, true)
      window.removeEventListener('touchend', up, true)
      window.removeEventListener('scroll', mark, true)
    }
  }, [])
  // Reconcile fresh data into the order model: first data adopts instantly
  // (mount — nothing to mis-tap yet); afterwards a changed order goes PENDING.
  useEffect(() => {
    if (!tasks) return
    const freshOrder = sortTasks(tasks, listSort).map(t => t.task_number)
    if (orderRef.current == null) {
      orderRef.current = freshOrder
      setPendingOrder(null)
      setOrderTick(t => t + 1)
      return
    }
    const changed =
      freshOrder.length !== orderRef.current.length ||
      freshOrder.some((n, i) => orderRef.current![i] !== n)
    setPendingOrder(changed ? freshOrder : null)
  }, [tasks, listSort])
  // Apply the pending order once the pointer has been quiet for a beat and
  // nothing is pressed — the redraw can't race a tap.
  useEffect(() => {
    if (!pendingOrder) return
    const iv = window.setInterval(() => {
      if (!pointerDownRef.current && Date.now() - lastPointerRef.current > 700) {
        orderRef.current = pendingOrder
        setPendingOrder(null)
        setOrderTick(t => t + 1)
      }
    }, 200)
    return () => window.clearInterval(iv)
  }, [pendingOrder])
  const chooseSort = (key: SortKey) => {
    // While results are on screen the pills re-order THEM; the root list keeps
    // the preference it was saved with (and 'relevance' is meaningless there,
    // so it is never persisted).
    if (searchResults !== null) {
      setSearchSort(key)
      return
    }
    orderRef.current = null // user-initiated: adopt the fresh order instantly
    setSort(key)
    try {
      localStorage.setItem('echo-task-sort', key)
    } catch {
      /* private mode */
    }
  }

  const navigate = useNavigate()
  // Which bot (if any) each thread belongs to: a chip on the row links to it.
  const botOf = useBotTaskIndex()
  // In the wide-screen master-detail shell this list renders as the left
  // lane under /tasks/:taskNumber — highlight the open task's row.
  const { taskNumber: activeParam } = useParams()
  const activeTask = activeParam ? Number(activeParam) : null
  const [searchParams, setSearchParams] = useSearchParams()
  // Active source filter from the Home stat tiles (?source=drafts|calendar).
  const sourceParam = (searchParams.get('source') || '').toLowerCase()
  const activeFilter = SOURCE_FILTERS[sourceParam] ?? null
  // "Today" narrows the Meetings view to meetings scheduled today (the
  // "Meetings today" tile links ?source=calendar&when=today).
  const todayOnly = (searchParams.get('when') || '').toLowerCase() === 'today'
  const clearFilter = () => {
    const next = new URLSearchParams(searchParams)
    next.delete('source')
    next.delete('when')
    setSearchParams(next, { replace: true })
  }
  const toggleToday = () => {
    const next = new URLSearchParams(searchParams)
    if (todayOnly) next.delete('when')
    else next.set('when', 'today')
    setSearchParams(next, { replace: true })
  }

  // Scheduled view (?view=scheduled): the recurring / future-dated work Neo
  // will do on a clock — rendered by ScheduledList in
  // place of the thread rows. The toggle lives in the URL so it deep-links
  // and survives nav-back like the source filters do.
  // Four views now, all in the URL so each deep-links and survives nav-back:
  // the live list, Scheduled, and the two lifecycle bins.
  const viewParam = (searchParams.get('view') || '').toLowerCase()
  const scheduledView = viewParam === 'scheduled'
  const binView: Exclude<ThreadLifecycle, 'active'> | null =
    viewParam === 'archived' ? 'archived'
      : viewParam === 'deleted' ? 'deleted'
        : null
  const setView = (v: 'all' | 'scheduled' | 'archived' | 'deleted') => {
    const next = new URLSearchParams(searchParams)
    if (v === 'all') next.delete('view')
    else next.set('view', v)
    setSearchParams(next, { replace: true })
  }

  // "Search with AI — Ask Neo" when a search finds nothing: a NEW thread
  // seeded with the query (the same seeded-chat path Home's Ask Neo uses).
  const askNeo = useStartNeoTask()
  const [creating, setCreating] = useState(false)
  // New is ALWAYS usable. `creating` used to be cleared only on
  // FAILURE: success navigated to the new thread, and in the lane beside an
  // open thread this page stays mounted across that navigation — so the
  // button kept `disabled` (greyed) for as long as the lane lived. It is now
  // a re-entrancy guard only (never `disabled`), cleared in `finally`.
  // Already sitting in an empty, fresh thread? A second empty thread helps
  // nobody — focus its composer instead.
  const startNewThread = async () => {
    if (creating) return
    const here = activeTask != null
      ? tasks?.find(t => t.task_number === activeTask) : undefined
    if (here && here.msg_count === 0) {
      const box = document.querySelector<HTMLElement>('[data-composer-input], #composer')
      if (box) { box.focus(); return }
    }
    setCreating(true)
    // A create that HANGS must not wedge New either (audit #7):
    // mid-restart the POST waits on nginx, `creating` stayed true, and every
    // further tap was silently ignored. Abandon it after a bounded wait.
    const ctl = new AbortController()
    const timer = setTimeout(() => ctl.abort(), NEW_TASK_TIMEOUT_MS)
    try {
      const { task_number } = await createTask(ctl.signal)
      navigate(`/tasks/${task_number}`)
    } catch {
      // stays on this page; the button is usable again below
    } finally {
      clearTimeout(timer)
      setCreating(false)
    }
  }

  // CALL NEO — the same conversation, entered by voice. It mints a thread
  // (server-side, via the call transport) and lands in it with the mic
  // already live; what you say becomes ordinary messages in an ordinary
  // thread. See neo/web/routes/calls.py.
  const [calling, setCalling] = useState(false)
  const startVoiceCall = async () => {
    if (calling) return
    // FIRST, synchronously, inside the tap: claim the audio unlock. Everything
    // after the await is outside the gesture, and on iOS an element that was
    // not played inside a gesture can never play at all — Neo would land in
    // the thread listening but unable to answer out loud.
    claimAudioGesture(`${import.meta.env.BASE_URL}silent.wav`)
    setCalling(true)
    try {
      const { task_number } = await startCall()
      navigate(`/tasks/${task_number}`, { state: { startCall: true } })
    } catch {
      setCalling(false)
    }
  }

  // ---- Thread lifecycle -------------------------------------------------
  // Delete and Archive both stop the work the server finds for the thread (its
  // worker, its reminders, its scheduled sends, self-driving). lifecycleNote
  // says what goes on. Delete parks it in a bin that auto-empties after
  // `purgeAfterDays`; Archive keeps it forever.
  const [purgeAfterDays, setPurgeAfterDays] = useState(30)
  const [selected, setSelected] = useState<Set<number>>(new Set())
  const [bulkBusy, setBulkBusy] = useState(false)
  const selecting = selected.size > 0

  // Switching views must not leave the previous view's rows (or a selection
  // made in it) on screen — acting on a stale selection after a tab change is
  // exactly how someone purges the wrong threads.
  const firstViewRef = useRef(true)
  useEffect(() => {
    setSelected(new Set())
    if (firstViewRef.current) {
      firstViewRef.current = false
      return // keep the cache-primed first paint
    }
    setTasks(null)
  }, [binView])

  const dropRows = (ns: number[]) => {
    const gone = new Set(ns)
    setTasks(prev => {
      const next = prev ? prev.filter(t => !gone.has(t.task_number)) : prev
      if (next && !binView) setCached('tasks', next)
      return next
    })
  }

  const runOne = async (n: number, fn: (n: number) => Promise<unknown>) => {
    dropRows([n]) // optimistic; a reload puts it back if the server refused
    try {
      const note = lifecycleNote(await fn(n))
      if (note) window.alert(note)
    } catch (e) {
      load()
      const note = lifecycleNote(e)
      if (note) window.alert(note)
    }
  }

  const handleDelete = (n: number) => runOne(n, deleteTask)
  const handleArchive = (n: number) => runOne(n, archiveTask)
  const handleRestore = (n: number) => runOne(n, restoreTask)

  // Optimistic toggle, in place (unlike runOne, starring never removes the
  // row) — rolls back if the request fails.
  const handleToggleStar = (n: number) => {
    const next = !tasks?.find(t => t.task_number === n)?.starred
    setTasks(prev => {
      const updated = prev
        ? prev.map(t => (t.task_number === n ? { ...t, starred: next } : t))
        : prev
      if (updated) setCached('tasks', updated)
      return updated
    })
    setTaskStarred(n, next).catch(() => {
      setTasks(prev => {
        const reverted = prev
          ? prev.map(t => (t.task_number === n ? { ...t, starred: !next } : t))
          : prev
        if (reverted) setCached('tasks', reverted)
        return reverted
      })
    })
  }
  const handlePurge = (n: number) => {
    if (!window.confirm(
      `Permanently delete thread #${n}? This removes its messages and files ` +
      'for good. There is no undo.')) return
    return runOne(n, purgeTask)
  }

  const toggleSelected = (n: number) =>
    setSelected(prev => {
      const next = new Set(prev)
      if (next.has(n)) next.delete(n)
      else next.add(n)
      return next
    })

  const runBulk = async (
    action: LifecycleAction,
    opts: { scope?: 'archived' | 'deleted' } = {},
  ) => {
    if (bulkBusy) return
    const ns = opts.scope ? [] : [...selected]
    if (!opts.scope && ns.length === 0) return
    const what = opts.scope
      ? `every thread in ${opts.scope === 'deleted' ? 'Deleted' : 'Archived'}`
      : `${ns.length} thread${ns.length === 1 ? '' : 's'}`
    if (action === 'purge' && !window.confirm(
      `Permanently delete ${what}? This removes their messages and files for ` +
      'good. There is no undo.')) return
    setBulkBusy(true)
    try {
      const note = lifecycleNote(
        await bulkLifecycle(action, opts.scope ? { scope: opts.scope } : { taskNumbers: ns }))
      if (note) window.alert(note)
      setSelected(new Set())
      // Stopping workers blocks on a grace window per thread, so the server
      // has really finished by the time this resolves — reload, don't guess.
      await load()
    } catch {
      await load()
    } finally {
      setBulkBusy(false)
    }
  }

  const [fetching, setFetching] = useState(false)
  // Incremental render window (see the sentinel below the list): first paint
  // mounts 60 rows instead of 200+, killing the nav-back main-thread hang.
  const [visibleCount, setVisibleCount] = useState(60)
  const growSentinelRef = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    const el = growSentinelRef.current
    if (!el) return
    const io = new IntersectionObserver(entries => {
      if (entries.some(e => e.isIntersecting)) {
        setVisibleCount(v => v + 80)
      }
    }, { rootMargin: '600px' })
    io.observe(el)
    return () => io.disconnect()
  })
  const load = useCallback((signal?: AbortSignal) => {
    setFetching(true)
    return getTasks(signal, binView ?? undefined)
      .then(r => {
        setTasks(r.tasks ?? [])
        // Only the live list is cached for instant first paint. Caching a bin
        // under the same key would flash somebody's Deleted threads into the
        // Tasks tab on the next cold load.
        if (!binView) setCached('tasks', r.tasks ?? [])
        if (r.purge_after_days) setPurgeAfterDays(r.purge_after_days)
        setError(null)
      })
      .catch(e => {
        if (signal?.aborted) return
        setError(e instanceof Error ? e.message : 'Failed to load tasks')
      })
      .finally(() => setFetching(false))
  }, [binView])

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal)
    // Identity, so an empty list can say WHO it's empty for (the standalone
    // PWA has its own cookie jar and may be signed in as a different account).
    getMe(ctrl.signal).then(setMe).catch(() => {})
    return () => ctrl.abort()
  }, [load])

  // Keep the list live WHILE it's on screen. Without this the list froze at its
  // last mount / pull-to-refresh: a task's icon, title, or status can change as
  // a turn runs (or the namer renames it), and the stale glyph stuck around.
  // Revalidate on focus + tab-visible, plus a gentle interval while visible.
  useEffect(() => {
    const revalidate = () => {
      if (document.visibilityState === 'visible') load()
    }
    window.addEventListener('focus', revalidate)
    document.addEventListener('visibilitychange', revalidate)
    const id = window.setInterval(revalidate, 15000)
    return () => {
      window.removeEventListener('focus', revalidate)
      document.removeEventListener('visibilitychange', revalidate)
      window.clearInterval(id)
    }
  }, [load])

  useRefreshHandler(() => {
    orderRef.current = null // user asked for fresh — reorder is expected
    return load()
  })

  // Search hits that aren't in the loaded page of tasks (the list fetches the
  // most-recent ~200; "#1883" can rank a task far older than that). Fetched
  // individually so the row still renders instead of silently vanishing.
  const [extraRows, setExtraRows] = useState<Map<number, TaskSummary>>(new Map())
  const tasksRef = useRef<TaskSummary[] | null>(null)
  tasksRef.current = tasks

  // Debounced search: task numbers ("1883", "#1883") resolve exactly;
  // anything else Neo ranks semantically.
  useEffect(() => {
    const q = query.trim()
    if (!q) {
      setSearchResults(null)
      setSearching(false)
      setExtraRows(new Map())
      setSearchSort('relevance') // next search starts ranked again
      return
    }
    const ctrl = new AbortController()
    setSearching(true)
    const t = setTimeout(() => {
      // TWO requests: the fast retrieval preview fills the list
      // in SQLite time; the ranked answer (a ~1-2s model call, cached per
      // query server-side) replaces it when it lands and is the final list.
      // A late preview never overwrites the ranked answer.
      let final = false
      const show = async (r: { task_numbers: number[] }) => {
          const nums = r.task_numbers ?? []
          setSearchResults(nums)
          const known = new Set((tasksRef.current ?? []).map(t => t.task_number))
          const missing = nums.filter(n => !known.has(n)).slice(0, 12)
          if (!missing.length) return
          const fetched = await Promise.all(
            missing.map(n =>
              // tail=1: only .task is read. A tail-less load projected the
              // WHOLE thread (2-4 s of server CPU on a big one) per result.
              getTask(n, ctrl.signal, 1).then(d => d.task).catch(() => null),
            ),
          )
          setExtraRows(prev => {
            const next = new Map(prev)
            for (const t of fetched) if (t) next.set(t.task_number, t)
            return next
          })
      }
      searchTasks(q, ctrl.signal, true)
        .then(r => {
          if (final) return
          if (r.ranked) {
            final = true
            setSearching(false)
          }
          return show(r)
        })
        .catch(() => {})
      searchTasks(q, ctrl.signal)
        .then(r => {
          if (final) return
          final = true
          return show(r)
        })
        .catch(() => {})
        .finally(() => { if (!ctrl.signal.aborted) setSearching(false) })
    }, 400)
    return () => {
      clearTimeout(t)
      ctrl.abort()
    }
  }, [query])

  // The rows to show: search results (ranked) when searching, else sorted.
  // A Home stat-tile filter (drafts / meetings) narrows whichever list is shown.
  const displayed: TaskSummary[] = (() => {
    if (!tasks) return []
    let rows: TaskSummary[]
    if (searchResults !== null) {
      const byNum = new Map(tasks.map(t => [t.task_number, t]))
      rows = searchResults
        .map(n => byNum.get(n) ?? extraRows.get(n))
        .filter((t): t is TaskSummary => !!t)
      rows = sortTasks(rows, resultSort)
    } else {
      // Render the HELD order (content updates in place); a changed order
      // sits in pendingOrder until the pointer-quiet gate applies it — see
      // the order model above.
      const byNumber = new Map(tasks.map(t => [t.task_number, t]))
      const order = orderRef.current ?? sortTasks(tasks, listSort).map(t => t.task_number)
      rows = order
        .map(n => byNumber.get(n))
        .filter((t): t is TaskSummary => !!t)
    }
    if (activeFilter) {
      if (activeFilter.category === 'meetings') {
        // Authoritative: real meeting-prep tasks carry is_meeting. Fall back to
        // the icon heuristic so pre-automation calendar-ish tasks still show.
        rows = rows.filter(
          t => t.is_meeting === true || taskCategory(t.title, t.summary) === 'meetings',
        )
      } else {
        rows = rows.filter(t => taskCategory(t.title, t.summary) === activeFilter.category)
      }
    }
    if (todayOnly) {
      rows = rows.filter(t => t.meeting_start != null && isToday(t.meeting_start))
    }
    // Top level only: while searching, worker threads stay findable.
    if (hideBots && searchResults === null) {
      rows = rows.filter(t => !isBotWorker(botOf[String(t.task_number)]))
    }
    return rows
  })()
  // Root-list bot WORKER threads currently hidden by the toggle (chip + count).
  const hiddenBotCount = hideBots && searchResults === null && tasks
    ? tasks.filter(t => isBotWorker(botOf[String(t.task_number)])).length
    : 0
  const hasBotTasks = Object.values(botOf).some(isBotWorker)
  const shownOrder = displayed.slice(0, visibleCount).map(t => t.task_number)
  const shownKey = shownOrder.join(',')
  // Runs after the rows hit the DOM, before the browser draws them. The swap
  // counts as SEEN only from the next animation frame, never earlier.
  useLayoutEffect(() => {
    const tr = paintRef.current!
    const order = shownKey ? shownKey.split(',').map(Number) : []
    if (!tr.commit(order)) return
    const raf = requestAnimationFrame(at => tr.paint(order, at))
    return () => cancelAnimationFrame(raf)
  }, [shownKey])

  // Open a row: what you see is what you get. WHICH thread a tap means is
  // decided the instant the finger LANDS (onPress), against the rows that
  // were DRAWN at that instant — not at lift-off. Two ways a reorder races
  // the finger, both seen on the owner's iPhone on nav-back:
  //  1. The new order is in the DOM but not yet drawn when the touch is
  //     dispatched (main thread busy redrawing): the touch hits the NEW row
  //     at that position; the screen showed the OLD one. -> the old one.
  //  2. The touch hit the right row, then the reorder landed mid-press and
  //     moved that row: its position at lift-off is a different slot. Deciding
  //     at landing keeps it on the row you touched.
  // See lib/paintedOrder.ts (what was drawn) and lib/tapResolve.ts (the rule).
  const pressRef = useRef<{ task: number; open: number } | null>(null)
  const pressRow = (taskNumber: number, index: number, landedAt: number) => {
    pressRef.current = {
      task: taskNumber,
      open: resolveTap({ taskNumber, index, downAt: landedAt, swap: paintRef.current!.swap() }),
    }
  }
  const openRow = (taskNumber: number) => {
    const p = pressRef.current
    pressRef.current = null
    navigate(`/tasks/${p && p.task === taskNumber ? p.open : taskNumber}`)
  }

  return (
    // Topo chart + SOFT colour glows, the Apps/Home backdrop at about half
    // strength (Avery: "a little more color ... so that the glass
    // stands out"). Fixed layers, `isolate` keeps the -z-10 inside main.
    <main className="isolate relative min-h-app text-ink">
      {/* In the lane the shell paints the one shared backdrop. */}
      {!inLane && <>
        <div aria-hidden className="ocean-topo pointer-events-none fixed inset-0 -z-10" />
        <div aria-hidden className="apps-aurora aurora-soft pointer-events-none fixed inset-0 -z-10 overflow-hidden">
          <span /><span /><span />
        </div>
      </>}
      {/* Same two-tone slab as a thread (Avery: "make the main app
          nav bar the frosty color, and keep the glass just on the search bar
          level"): the header blurs hard (.glass-frost), the nav row adds the
          denser .glass-slab-top tint, and the search row is the plain glass. */}
      <TopBar
        title="Tasks"
        compact={inLane}
        busy={fetching || pendingOrder != null}
        actions={
          // Beside an open task the lane is narrow (24rem), so it keeps only
          // New, as a square icon button (Avery: "there should
          // still be a new task button as well so you can create a new task
          // from there"). Call stays on the full Tasks page.
          inLane ? (<>
            <button
              type="button"
              onClick={startNewThread}
              aria-busy={creating || undefined}
              aria-label="New conversation"
              title="New conversation"
              data-lane-new=""
              className="grid size-8 shrink-0 place-items-center rounded-full bg-ink text-canvas transition hover:brightness-110 disabled:opacity-50"
            >
              <Plus size={14} weight="bold" />
            </button>
          </>) : <>
            <button
              type="button"
              onClick={startVoiceCall}
              disabled={calling}
              aria-label="Call Neo"
              className={TOP_BAR_SECONDARY_PILL}
            >
              <PhoneCall size={13} weight="fill" />
              <span className="hidden sm:inline">{calling ? 'Calling…' : 'Call'}</span>
            </button>
            <button
              type="button"
              onClick={startNewThread}
              aria-busy={creating || undefined}
              aria-label="New conversation"
              className={TOP_BAR_PRIMARY_PILL}
            >
              <Plus size={13} weight="bold" />
              <span className="hidden sm:inline">New</span>
            </button>
          </>
        }
      >
        <div className="mx-auto max-w-[64rem] px-4 pb-3 pt-2.5 sm:px-8">
          {/* Mic at the right end dictates into the box (never submits). */}
          <DictationSearchInput
            value={query}
            onChange={setQuery}
            placeholder="Search tasks by meaning…"
            searching={searching}
          />
        </div>
      </TopBar>

      <div className="mx-auto flex max-w-[64rem] flex-wrap items-center gap-1.5 px-4 pt-4 sm:px-8">
        {([
          ['all', 'Tasks'],
          ['scheduled', 'Scheduled'],
          ['archived', 'Archived'],
          ['deleted', 'Deleted'],
        ] as const).map(([k, lbl]) => {
          const active = k === 'all' ? !scheduledView && !binView : viewParam === k
          return (
            <button
              key={k}
              type="button"
              onClick={() => setView(k)}
              aria-pressed={active}
              className={clsx(
                'rounded-pill px-3 py-1 text-2xs font-medium transition',
                active ? 'bg-ink text-canvas' : 'bg-bubble text-ink-soft hover:text-ink',
              )}
            >
              {lbl}
            </button>
          )
        })}
        {binView && (tasks?.length ?? 0) > 0 && (
          // "Hard delete all" — the top-of-page escape hatch. The server
          // resolves the bin itself through the owner-scoped store, so this
          // can only ever reach your own threads.
          <button
            type="button"
            disabled={bulkBusy}
            onClick={() => runBulk('purge', { scope: binView })}
            className="ml-auto rounded-pill bg-red-500/10 px-3 py-1 text-2xs font-medium text-red-600 transition hover:bg-red-500/20 disabled:opacity-50"
          >
            {bulkBusy ? 'Deleting…' : `Delete all ${binView === 'deleted' ? 'permanently' : 'in Archive'}`}
          </button>
        )}
      </div>

      {binView === 'deleted' && (
        <p className="mx-auto max-w-[64rem] px-4 pt-2 text-2xs text-ink-muted sm:px-8">
          Deleted threads are kept for {purgeAfterDays} days, then permanently
          deleted. Neo stopped the workers it found, their reminders and
          scheduled sends. It cannot tell when work moved into another open
          thread.
        </p>
      )}
      {binView === 'archived' && (
        <p className="mx-auto max-w-[64rem] px-4 pt-2 text-2xs text-ink-muted sm:px-8">
          Archived threads are kept indefinitely and start nothing new on
          their own. Neo stopped the work it found, but it cannot tell when work
          moved into another open thread. Restore one to put it back in
          Tasks.
        </p>
      )}

      {selecting && (
        // Multi-select bar: appears the moment anything is ticked, in any
        // view, and offers only the moves that make sense from where you are.
        <div className="sticky top-0 z-20 mx-auto mt-3 flex max-w-[64rem] flex-wrap items-center gap-2 rounded-card bg-ink px-4 py-2 text-canvas sm:px-8">
          <span className="text-2xs font-medium tnum">{selected.size} selected</span>
          <button
            type="button"
            onClick={() => setSelected(new Set())}
            className="text-2xs text-canvas/70 underline-offset-2 hover:underline"
          >
            Clear
          </button>
          <span className="ml-auto flex flex-wrap items-center gap-2">
            {binView && (
              <button
                type="button"
                disabled={bulkBusy}
                onClick={() => runBulk('restore')}
                className="rounded-pill bg-canvas/15 px-3 py-1 text-2xs font-medium hover:bg-canvas/25 disabled:opacity-50"
              >
                Restore
              </button>
            )}
            {binView !== 'archived' && (
              <button
                type="button"
                disabled={bulkBusy}
                onClick={() => runBulk('archive')}
                className="rounded-pill bg-canvas/15 px-3 py-1 text-2xs font-medium hover:bg-canvas/25 disabled:opacity-50"
              >
                Archive
              </button>
            )}
            {binView !== 'deleted' && (
              <button
                type="button"
                disabled={bulkBusy}
                onClick={() => runBulk('delete')}
                className="rounded-pill bg-canvas/15 px-3 py-1 text-2xs font-medium hover:bg-canvas/25 disabled:opacity-50"
              >
                Delete
              </button>
            )}
            <button
              type="button"
              disabled={bulkBusy}
              onClick={() => runBulk('purge')}
              className="rounded-pill bg-red px-3 py-1 text-2xs font-medium text-on-red transition hover:brightness-110 disabled:opacity-50"
            >
              {bulkBusy ? 'Working…' : 'Delete forever'}
            </button>
          </span>
        </div>
      )}
      {scheduledView ? (
        <ScheduledList />
      ) : error ? (
        <EmptyState
          title="Couldn't load tasks"
          detail={error}
          action={
            <button
              type="button"
              onClick={() => window.location.reload()}
              className="rounded-pill bg-ink px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-canvas hover:brightness-110"
            >
              Retry
            </button>
          }
        />
      ) : tasks === null ? (
        <LoadingState />
      ) : tasks.length === 0 ? (
        <EmptyState
          title="No tasks yet"
          detail="When Neo picks up work, it'll show up here."
          action={
            me && (
              <div className="flex flex-col items-center gap-2">
                <p className="text-2xs text-ink-muted">
                  Signed in as <span className="font-medium text-ink-soft">{me.email}</span>
                  {me.provider ? ` · ${me.provider}` : ''}
                </p>
                <a
                  href="/logout"
                  onClick={() => { clearPaintCache(); forgetLogin() }}
                  className="rounded-pill bg-bubble px-3 py-1.5 text-2xs font-medium text-ink-soft hover:text-ink"
                >
                  Switch account
                </a>
              </div>
            )
          }
        />
      ) : (
        <>
          {activeFilter && (
            <div className="mx-auto flex max-w-[64rem] items-center gap-2 px-4 pt-4 sm:px-8">
              <span className="inline-flex items-center gap-1.5 rounded-pill bg-blue-soft px-2.5 py-1 text-2xs font-medium text-blue-deep">
                {activeFilter.label}
                <span className="tnum tabular-nums text-blue/70">{displayed.length}</span>
                <button
                  type="button"
                  onClick={clearFilter}
                  aria-label={`Clear ${activeFilter.label} filter`}
                  className="-mr-0.5 rounded-full p-0.5 transition-colors hover:bg-blue/15"
                >
                  <X size={11} weight="bold" />
                </button>
              </span>
              {activeFilter.category === 'meetings' && (
                <button
                  type="button"
                  onClick={toggleToday}
                  aria-pressed={todayOnly}
                  className={
                    'inline-flex items-center gap-1.5 rounded-pill px-2.5 py-1 text-2xs font-medium transition-colors ' +
                    (todayOnly
                      ? 'bg-blue text-on-blue'
                      : 'bg-bubble text-ink-soft hover:text-ink')
                  }
                >
                  Today
                </button>
              )}
              <span className="text-2xs text-ink-muted">Filtered · </span>
              <button
                type="button"
                onClick={clearFilter}
                className="text-2xs font-medium uppercase tracking-wide text-ink-muted hover:text-ink"
              >
                clear
              </button>
            </div>
          )}
          {searchResults !== null && (
            <div className="mx-auto flex max-w-[64rem] items-center gap-2 px-4 pt-4 text-2xs text-ink-muted sm:px-8">
              <span>
                {searching
                  ? 'Searching…'
                  : `${displayed.length} result${displayed.length === 1 ? '' : 's'} for “${query.trim()}”`}
              </span>
              <button
                type="button"
                onClick={() => setQuery('')}
                className="ml-auto rounded-pill bg-bubble px-2.5 py-0.5 font-medium text-ink-soft hover:text-ink"
              >
                Clear
              </button>
            </div>
          )}
          {/* Sort control — the same pills order the root list and a set of
              search results. Searching prepends "Best
              match", the ranked order the server returned, and starts there;
              the root list defaults to Newest. Wraps rather than overflows,
              since Cost makes five pills on a phone. */}
          <div
            className={clsx(
              'mx-auto flex max-w-[64rem] flex-wrap items-center gap-1.5 px-4 sm:px-8',
              searchResults !== null ? 'pt-2' : 'pt-4',
            )}
          >
            <span className="mr-1 text-2xs uppercase tracking-wide text-ink-muted">Sort</span>
            {(searchResults !== null
              ? [RELEVANCE_OPTION, ...sortOptions(showCost)]
              : sortOptions(showCost)
            ).map(o => {
              const active = (searchResults !== null ? resultSort : listSort) === o.key
              return (
                <button
                  key={o.key}
                  type="button"
                  onClick={() => chooseSort(o.key)}
                  aria-pressed={active}
                  className={clsx(
                    'rounded-pill px-3 py-1 text-2xs font-medium transition',
                    active ? 'bg-ink text-canvas' : 'bg-bubble text-ink-soft hover:text-ink',
                  )}
                >
                  {o.label}
                </button>
              )
            })}
            <button
              type="button"
              onClick={() => setThin(!thin)}
              aria-pressed={thin}
              aria-label="Thin rows"
              title={thin ? 'Thin rows on: one line per thread' : 'Thin rows: one line per thread, like an inbox'}
              data-thin-toggle
              className={clsx(
                'ml-auto inline-flex items-center gap-1 rounded-pill px-2.5 py-1 text-2xs font-medium transition',
                thin ? 'bg-ink text-canvas' : 'bg-bubble text-ink-soft hover:text-ink',
              )}
            >
              <Rows size={12} weight="bold" />
              <span className="hidden sm:inline">Thin</span>
            </button>
            {searchResults === null && (hasBotTasks || hideBots) && (
              <button
                type="button"
                onClick={() => setHideBots(!hideBots)}
                aria-pressed={hideBots}
                aria-label="Hide bot workers"
                title={hideBots
                  ? 'Bot worker threads hidden here; bot home threads stay (search still finds workers). Tap to show them.'
                  : 'Hide bot worker threads from this list; bot home threads stay (search still finds them)'}
                data-hide-bots-toggle
                className={clsx(
                  'inline-flex items-center gap-1 rounded-pill px-2.5 py-1 text-2xs font-medium transition',
                  hideBots ? 'bg-ink text-canvas' : 'bg-bubble text-ink-soft hover:text-ink',
                )}
              >
                <Robot size={12} weight="bold" />
                <span className="hidden sm:inline">
                  {hideBots ? `Workers hidden${hiddenBotCount ? ` (${hiddenBotCount})` : ''}` : 'Hide bot workers'}
                </span>
              </button>
            )}
            {searchResults === null && (
              <span className="text-2xs text-ink-muted tnum">
                {activeFilter || hiddenBotCount
                  ? `${displayed.length} shown`
                  : `${tasks.length}${tasks.length >= 50 ? '+' : ''} shown`}
              </span>
            )}
          </div>
          {/* Each task is a pane of clear glass, like the Apps tiles (Avery:
              "the tasks themselves should be transparent glass
              like the apps, not just nothing with a divider"). */}
          <ul
            data-thin={thin ? '' : undefined}
            className={clsx('mx-auto flex max-w-[64rem] flex-col pt-2', thin ? 'gap-1' : 'gap-2.5', inLane ? 'px-3' : 'px-4 sm:px-8')}
          >
            {displayed.slice(0, visibleCount).map((t, rowIndex) => {
              const status = normalizeStatus(t.status)
              const surfaces = (t.surfaces ?? []).filter(s => s.enabled)
              const primary = surfaces[0]
              const sty = surfaceStyle(primary?.key ?? t.task_kind ?? 'echo')
              const picked = selected.has(t.task_number)
              const bot = botOf[String(t.task_number)]
              const openBot = (e: React.MouseEvent) => {
                e.stopPropagation()
                if (!bot || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return
                e.preventDefault()
                navigate(`/bots/${encodeURIComponent(bot.slug)}`)
              }
              const botHref = bot ? `${import.meta.env.BASE_URL}bots/${encodeURIComponent(bot.slug)}` : ''
              const dot = status === 'pending'
                ? 'bg-orange animate-pulse'
                : t.needs_you ? 'border-2 border-blue bg-paper' : (STATUS_DOT[status] ?? 'bg-ink-muted')
              return (
                <li key={t.task_number} className="flex items-start gap-2">
                  {/* Multi-select tick. Always present so one tap starts a
                      selection; it only takes space, never the row's tap. */}
                  <label
                    className={clsx(
                      thin ? 'mt-3' : 'mt-6',
                      'flex shrink-0 cursor-pointer items-center transition-opacity',
                      picked || selecting ? 'opacity-100' : 'opacity-30 hover:opacity-100',
                    )}
                    onClick={e => e.stopPropagation()}
                  >
                    <input
                      type="checkbox"
                      checked={picked}
                      onChange={() => toggleSelected(t.task_number)}
                      aria-label={`Select thread #${t.task_number}`}
                      className="h-4 w-4 cursor-pointer accent-blue"
                    />
                  </label>
                  <div className="min-w-0 flex-1">
                  <SwipeableRow
                    className="rounded-2xl"
                    onPress={landedAt => pressRow(t.task_number, rowIndex, landedAt)}
                    onOpen={() => openRow(t.task_number)}
                    linkProps={neoLinkProps(`/tasks/${t.task_number}`, t.title || `Thread #${t.task_number}`)}
                    onDelete={() =>
                      binView === 'deleted'
                        ? handlePurge(t.task_number)
                        : handleDelete(t.task_number)}
                    onArchive={
                      binView ? undefined : () => handleArchive(t.task_number)}
                  >
                  {thin ? (
                  // THIN ROW: a Gmail list row — one ~40px line:
                  // status dot, bot pill + worker dots, title, muted snippet,
                  // time. Everything else lives one tap away in the thread.
                  <div
                    className={clsx(
                      'task-glass group flex h-10 w-full cursor-pointer items-center gap-2 rounded-lg border text-left text-[13px]',
                      inLane ? 'px-2.5' : 'px-3',
                      'transition-colors',
                    )}
                    data-active={t.task_number === activeTask ? '' : undefined}
                    data-thin-row
                  >
                    <span
                      className={clsx('h-2.5 w-2.5 shrink-0 rounded-full', dot)}
                      aria-label={status === 'pending' ? 'working' : t.needs_you ? 'waiting for you' : status}
                    />
                    {bot && <BotRowBadge bot={bot} href={botHref} onOpen={openBot} thin />}
                    <span className="min-w-0 shrink truncate font-medium text-ink">{t.title || `Thread #${t.task_number}`}</span>
                    {t.summary && t.summary !== t.title && (
                      <span className="hidden min-w-0 flex-1 truncate text-ink-muted sm:block">· {t.summary}</span>
                    )}
                    <span className="ml-auto flex shrink-0 items-center gap-1.5 pl-1 text-2xs text-ink-muted tnum">
                      {t.self_driving && (
                        <SteeringWheel size={12} weight="fill" className="text-blue" aria-label="autopilot" />
                      )}
                      {t.starred && <Star size={12} weight="fill" className="text-orange" aria-label="starred" />}
                      <span>{fmtShort(t.last_active_at)}</span>
                    </span>
                  </div>
                  ) : (
                  <div
                    className={clsx(
                      'task-glass group flex w-full cursor-pointer items-start gap-3 rounded-2xl border py-3.5 text-left',
                      inLane ? 'px-3' : 'px-3.5',
                      'transition-colors',
                    )}
                    data-active={t.task_number === activeTask ? '' : undefined}
                  >
                    <div className="relative shrink-0 pt-0.5">
                      {t.blank ? (
                        <span
                          className="flex h-9 w-9 items-center justify-center rounded-card border border-dashed border-line bg-transparent"
                          aria-label="No content captured"
                        />
                      ) : t.icon_url && !iconFailed.has(t.task_number) ? (
                        <span className="flex h-9 w-9 items-center justify-center overflow-hidden rounded-card bg-paper ring-1 ring-line">
                          <img
                            src={t.icon_url}
                            alt=""
                            className="h-6 w-6 object-contain"
                            loading="lazy"
                            onError={() => setIconFailed(s => new Set(s).add(t.task_number))}
                          />
                        </span>
                      ) : (
                        // A bot's thread wears the bot purple
                        // so bot rows stand apart from ordinary tasks.
                        <span
                          className={clsx(
                            'flex h-9 w-9 items-center justify-center rounded-card text-[20px] leading-none',
                            bot ? 'bg-purple-soft text-purple-deep ring-1 ring-purple' : 'bg-bubble',
                          )}
                          data-bot-icon={bot ? '' : undefined}
                        >
                          {bot ? <Robot size={20} weight="fill" /> : taskIcon(t.title, t.summary)}
                        </span>
                      )}
                      {status === 'pending' ? (
                        // WORKING wins ("the working status
                        // doesn't reflect properly on task list page" — unread
                        // used to override it, so a running thread with new
                        // messages showed only the hollow ring). Both signals
                        // survive: the cycler says working, and its ring turns
                        // blue when the thread also needs you.
                        <span
                          className={clsx(
                            'absolute -bottom-1 -right-1 flex h-[17px] w-[17px] items-center justify-center rounded-full bg-canvas ring-2',
                            t.needs_you ? 'ring-blue' : 'ring-canvas',
                          )}
                          aria-label={t.needs_you ? 'working — needs you' : 'working'}
                        >
                          <StatusCycler status="pending" size={12} />
                        </span>
                      ) : t.needs_you ? (
                        // The thread is waiting on YOU: the hollow blue ring
                        // (white center) — can't be confused with the filled
                        // green done dot. Driven by needs_you (a card still
                        // wants a tap), NOT unread: unread lit on narration
                        // beats, watcher no-ops and progress stamps, so 10+ of
                        // these rings were false at once.
                        // Clears when the card is tapped, not when you look.
                        <span
                          className="absolute -bottom-0.5 -right-0.5 h-3 w-3 rounded-full border-2 border-blue bg-paper ring-2 ring-canvas"
                          aria-label="waiting for you"
                        />
                      ) : (
                        <span
                          className={clsx(
                            'absolute -bottom-0.5 -right-0.5 h-3 w-3 rounded-full ring-2 ring-canvas',
                            STATUS_DOT[status] ?? 'bg-ink-muted',
                          )}
                          aria-label={status}
                        />
                      )}
                    </div>
                    <div className="flex-1 min-w-0">
                      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 whitespace-nowrap text-2xs uppercase tracking-wide text-ink-muted tnum">
                        <span className="font-mono">#{t.task_number}</span>
                        {primary && (
                          <>
                            <span aria-hidden="true">·</span>
                            <span
                              className={clsx(
                                'rounded-pill px-1.5 py-0.5 font-medium normal-case tracking-normal',
                                sty.bg,
                                sty.color,
                              )}
                            >
                              {/vulcan/i.test(primary.label) ? 'Web' : primary.label}
                            </span>
                          </>
                        )}
                        {/* Part of a bot (Avery): a filled BOT pill naming the bot
                            (tap -> its page, stopped at the pointer level
                            like the star), its role, worker dots and the
                            last run. */}
                        {bot && (
                          <>
                            <span aria-hidden="true">·</span>
                            <BotRowBadge bot={bot} href={botHref} onOpen={openBot} />
                          </>
                        )}
                        {/* Self-driving wheel, same visual language as the
                            thread header: blue filled wheel = drafts mode,
                            rainbow chip = hands-free (auto). Rows without the
                            wheel armed show nothing. */}
                        {t.self_driving && (
                          <>
                            <span aria-hidden="true">·</span>
                            {t.self_driving_mode === 'auto' ? (
                              <span
                                className="rainbow-wheel inline-flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded-full"
                                role="img"
                                aria-label="full autopilot"
                              >
                                <SteeringWheel size={10} weight="fill" className="text-white" />
                              </span>
                            ) : (
                              <span
                                className="inline-flex shrink-0 items-center text-blue"
                                role="img"
                                aria-label="autopilot"
                              >
                                <SteeringWheel size={13} weight="fill" />
                              </span>
                            )}
                          </>
                        )}
                        {fmtRelative(t.last_active_at) && (
                          <>
                            <span aria-hidden="true">·</span>
                            <span>{fmtRelative(t.last_active_at)}</span>
                          </>
                        )}
                        {(t.msg_count ?? 0) > 0 && (
                          <>
                            <span aria-hidden="true">·</span>
                            <span className="inline-flex items-center gap-1 normal-case tracking-normal">
                              <ChatCircle size={11} weight="duotone" />
                              {t.msg_count}
                            </span>
                          </>
                        )}
                        {/* Who it's shared with: people icon,
                            overlapping initials for the first few, "+N" for
                            the rest; the emails are in the title. Nothing
                            when it isn't shared. */}
                        {rowShares(t).length > 0 && (
                          <>
                            <span aria-hidden="true">·</span>
                            <SharedWithChip shares={rowShares(t)} />
                          </>
                        )}
                        {/* What this thread has cost so far, across every
                            turn and every worker it ran. Muted on purpose:
                            it's a sense-of-scale signal, not a headline.
                            */}
                        {showCost && fmtUSD(t.cost_usd) && (
                          <>
                            <span aria-hidden="true">·</span>
                            <span
                              className="inline-flex items-center gap-0.5 normal-case tracking-normal text-ink-mute"
                              title={`${fmtUSD(t.cost_usd)} spent on this thread${
                                t.cost_turns ? ` over ${t.cost_turns} turns` : ''}`}
                            >
                              <CurrencyDollar size={11} weight="bold" />
                              {fmtUSD(t.cost_usd).replace('$', '')}
                            </span>
                          </>
                        )}
                        {/* Tool logos ride the meta row:
                            their own line at the bottom made every card a
                            line taller. Logos only; the count is in the
                            title/aria-label. */}
                        {t.tools && t.tools.length > 0 && (
                          <>
                            <span aria-hidden="true">·</span>
                            <ToolsUsed tools={t.tools} iconsOnly className="normal-case tracking-normal" />
                          </>
                        )}
                      </div>
                      <p className="mt-0.5 truncate text-[15px] font-medium text-ink">{t.title}</p>
                      {t.summary && t.summary !== t.title && (
                        <p className="mt-0.5 truncate text-[13px] text-ink-soft">{t.summary}</p>
                      )}
                    </div>
                    <div className="flex items-center gap-1 pt-1">
                      <button
                        type="button"
                        // SwipeableRow's tap-to-open lives on Pointer events on
                        // its wrapping div (not just onClick), so a tap here
                        // must be stopped at the pointer level too or it also
                        // fires onOpen and navigates away from the list.
                        onPointerDown={e => e.stopPropagation()}
                        onPointerUp={e => e.stopPropagation()}
                        onClick={e => { e.stopPropagation(); handleToggleStar(t.task_number) }}
                        aria-label={t.starred ? 'Unstar thread' : 'Star thread'}
                        aria-pressed={!!t.starred}
                        className={clsx(
                          'rounded-full p-1 transition-opacity',
                          t.starred
                            ? 'text-orange opacity-100'
                            : 'text-ink-muted opacity-0 group-hover:opacity-100 hover:text-orange',
                        )}
                      >
                        <Star size={15} weight={t.starred ? 'fill' : 'regular'} />
                      </button>
                      <CaretRight
                        size={14}
                        weight="bold"
                        className="text-ink-muted opacity-0 transition-opacity group-hover:opacity-100"
                      />
                    </div>
                  </div>
                  )}
                  </SwipeableRow>
                  {binView && (
                    // In a bin the actions are spelled out, not swiped for:
                    // Restore is the common one and "Delete forever" has to
                    // be unambiguous about what it does.
                    <div className="flex flex-wrap items-center gap-2 pb-3">
                      <button
                        type="button"
                        onClick={() => handleRestore(t.task_number)}
                        className="rounded-pill bg-bubble px-3 py-1 text-2xs font-medium text-ink-soft transition hover:text-ink"
                      >
                        Restore
                      </button>
                      <button
                        type="button"
                        onClick={() => handlePurge(t.task_number)}
                        className="rounded-pill bg-red-500/10 px-3 py-1 text-2xs font-medium text-red-600 transition hover:bg-red-500/20"
                      >
                        Delete forever
                      </button>
                      {binView === 'archived' && (
                        <button
                          type="button"
                          onClick={() => handleDelete(t.task_number)}
                          className="rounded-pill bg-bubble px-3 py-1 text-2xs font-medium text-ink-soft transition hover:text-ink"
                        >
                          Move to Deleted
                        </button>
                      )}
                      {binView === 'deleted' && typeof t.purge_in_days === 'number' && (
                        <span
                          className={clsx(
                            'text-2xs tnum',
                            t.purge_in_days <= 3 ? 'font-medium text-red-600' : 'text-ink-muted',
                          )}
                        >
                          {t.purge_in_days === 0
                            ? 'Deletes permanently today'
                            : `Deletes permanently in ${t.purge_in_days} day${t.purge_in_days === 1 ? '' : 's'}`}
                        </span>
                      )}
                    </div>
                  )}
                  </div>
                </li>
              )
            })}
          </ul>
          {/* Incremental render: mounting all 200 rows at once blocked the
              phone's main thread for hundreds of ms on nav-back (the "hang" —
              during which nothing, including the rainbow rule, can animate).
              The sentinel grows the window as you scroll toward it. */}
          {visibleCount < displayed.length && (
            <div
              ref={growSentinelRef}
              className="px-4 py-4 text-center text-2xs text-ink-muted"
            >
              {displayed.length - visibleCount} more…
            </div>
          )}
          {showAskNeo(query, searchResults, searching, displayed.length) && (
            <div className="mx-auto flex max-w-[64rem] flex-col items-center gap-2 px-4 py-12 text-center sm:px-8">
              <p className="text-[15px] font-medium text-ink">Nothing found for “{query.trim()}”</p>
              <p className="text-[13px] text-ink-muted">
                Neo can look further: your mail, notes and tasks.
              </p>
              <button
                type="button"
                onClick={() => void askNeo.start('search', askNeoSearchPrompt(query), `Search: ${query.trim()}`)}
                disabled={!!askNeo.busy}
                data-testid="search-ask-neo"
                className="mt-1 inline-flex items-center gap-1.5 rounded-pill bg-ink px-3.5 py-1.5 text-[13px] font-medium text-canvas transition hover:brightness-110 disabled:opacity-60"
              >
                <Sparkle size={14} weight="fill" />
                {askNeo.busy ? 'Opening…' : 'Search with AI — Ask Neo'}
              </button>
              {askNeo.error && (
                <p className="text-2xs text-danger">Couldn't start the search: {askNeo.error}</p>
              )}
            </div>
          )}
          {activeFilter && displayed.length === 0 && (
            <div className="mx-auto max-w-[64rem] px-4 py-16 sm:px-8 text-center">
              <p className="text-[15px] font-medium text-ink">
                No {activeFilter.label.toLowerCase()} tasks
              </p>
              <p className="mt-1 text-[13px] text-ink-muted">
                Nothing here matches this filter.{' '}
                <button
                  type="button"
                  onClick={clearFilter}
                  className="font-medium text-blue hover:underline"
                >
                  Show all tasks
                </button>
              </p>
            </div>
          )}
          <div className="mx-auto max-w-[64rem] px-4 py-12 sm:px-8 text-center text-2xs text-ink-muted">
            {searchResults !== null
              ? `Showing ${displayed.length} search ${displayed.length === 1 ? 'result' : 'results'}`
              : activeFilter
              ? `Showing ${displayed.length} ${activeFilter.label.toLowerCase()} ${displayed.length === 1 ? 'task' : 'tasks'} of ${tasks.length}`
              : hiddenBotCount
              ? `Showing ${displayed.length} of ${tasks.length} tasks (${hiddenBotCount} bot ${hiddenBotCount === 1 ? 'worker' : 'workers'} hidden)`
              : `Showing ${tasks.length} ${tasks.length === 1 ? 'task' : 'tasks'}`}
          </div>
        </>
      )}
    </main>
  )
}

function LoadingState() {
  return (
    <ul className="mx-auto flex max-w-[64rem] flex-col gap-2.5 px-4 pt-2 sm:px-8" aria-busy="true">
      {Array.from({ length: 5 }).map((_, i) => (
        <li key={i} className="task-glass flex items-start gap-3 rounded-2xl border px-3.5 py-3.5">
          <span className="mt-1 inline-block h-4 w-4 animate-pulse rounded-pill bg-line" />
          <div className="flex-1 space-y-2">
            <span className="block h-2.5 w-24 animate-pulse rounded-pill bg-line" />
            <span className="block h-3.5 w-2/3 animate-pulse rounded-pill bg-line" />
            <span className="block h-3 w-1/2 animate-pulse rounded-pill bg-line" />
          </div>
        </li>
      ))}
    </ul>
  )
}

function EmptyState({
  title,
  detail,
  action,
}: {
  title: string
  detail?: string
  action?: React.ReactNode
}) {
  return (
    <div className="mx-auto flex max-w-[64rem] flex-col items-center gap-3 px-4 py-24 text-center sm:px-8">
      <NeoAvatar size="lg" />
      <p className="text-[17px] font-medium text-ink">{title}</p>
      {detail && <p className="max-w-[28rem] text-[14px] text-ink-soft">{detail}</p>}
      {action}
    </div>
  )
}
