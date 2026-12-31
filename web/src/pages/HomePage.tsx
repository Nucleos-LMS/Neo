import {
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import { createPortal } from 'react-dom'
import { Link, useNavigate } from 'react-router-dom'
import clsx from 'clsx'
import { AccentButton } from '../components/ui'
import { OnboardingBanner } from './OnboardingPage'
import { TopBar, TOP_BAR_ICON_BUTTON } from '../components/TopBar'
import { readPaint, usePaintState, writePaint } from '../lib/paintCache'
import {
  acceptSnapshot,
  snapshotKey,
  SNAPSHOT_MAX_COVER_MS,
  type CardSnapshot,
} from '../lib/cardSnapshot'
import {
  acceptHeight,
  applyHeight,
  DEFAULT_CARD_PX,
  heightKey,
  initialFit,
  type CardFit,
} from '../lib/cardHeight'
import { TileAsk, TileChromeCtx, TILE_HEAD_PAD } from './home/tileChrome'
import { withRefreshNonce } from '../lib/cardRefresh'
import { askFromAppMessage } from '../lib/askNeo'

import { TodayMeetings } from './home/TodayMeetings'
import { OpenTaskPanelCtx, ago, useAskNeoAboutApp, useStartNeoTask } from './home/shared'
import {
  Archive,
  DotsSixVertical,
  CaretRight,
  CaretDown,
  Check,
  EnvelopeSimple,
  ListChecks,
  PaperPlaneTilt,
  CalendarBlank,
  Sparkle,
  Warning,
  X,
  ArrowSquareOut,
  ArrowsInSimple,
  ArrowsOutSimple,
  ChatCircleText,
  ArrowsClockwise,
  Plus,
  SquaresFour,
  Laptop,
  HandWaving,
  GearSix,
  ArrowCounterClockwise,
  Buildings,
} from '@phosphor-icons/react'
import { AppLogo } from '../components/AppLogo'
import { TaskPanel, TASK_PANEL_CLEARANCE } from '../components/TaskPanel'
import { StatusCycler } from '../components/StatusCycler'
import { PushPrompt } from '../components/PushPrompt'
import { useAutoRefresh, useRefreshAll, useRefreshHandler } from '../lib/refresh'
import { getHome,
  getTasks,
  getTriage,
  dismissTriageItem,
  openTriageItem,
  getMe,
  getInbox,
  getInboxMessage,
  archiveInboxMessage,
  unarchiveInboxMessage,
  createTask,
  postMessage,
  getSettings,
  updateSettings,
  listOrgApps,
  getHomeTiles,
  type HomeTile,
  getOrgHomeTemplate,
  putOrgHomeTemplate,
  type OrgHomeTemplate,
  isAdminRole,
  mintAppUrl,
  getAppCard,
  runApp,
  type AppCard,
  getDesktopStatus,
  type DesktopDevice,
  type OrgApp,
  type HomeCard,
  type HomeSummary,
  type HomeRow,
  type TriageItem,
  type Me,
  type InboxMessage,
} from '../lib/api'

/**
 * Home surface (B3). An at-a-glance landing dashboard consuming /api/home —
 * the same `neo_aggregator.home_summary` shape the Jinja Home view renders:
 * four headline counts (tasks in flight / drafts pending / meetings today /
 * new since triage) plus a recent-activity list pulled across every source.
 * Read-only; rows that map to a Neo task deep-link into the chat thread.
 */

/** Source key → pill colors, mirroring TaskListPage's SOURCE_META. */
const SOURCE_STYLE: Record<string, { color: string; bg: string }> = {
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

function sourceStyle(key: string) {
  return SOURCE_STYLE[key.toLowerCase()] ?? { color: 'text-ink-soft', bg: 'bg-bubble' }
}

/** Best-effort relative-ish freshness label from the row's ISO timestamp. */
function freshnessLabel(row: HomeRow): string | null {
  const iso = row.freshness
  if (!iso) return null
  const t = Date.parse(iso)
  if (Number.isNaN(t)) return null
  const diffMs = Date.now() - t
  const mins = Math.round(diffMs / 60000)
  if (mins < 1) return 'just now'
  if (mins < 60) return `${mins}m ago`
  const hrs = Math.round(mins / 60)
  if (hrs < 24) return `${hrs}h ago`
  const days = Math.round(hrs / 24)
  if (days < 7) return `${days}d ago`
  try {
    return new Date(t).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
  } catch {
    return null
  }
}

/** Signature gradient stripe — reused from the thread header. */
const STRIPE = 'var(--color-stripe)'

/* -------------------------------- Triage --------------------------------- */

type Priority = 'high' | 'medium' | 'low'
const PRIORITY_META: Record<Priority, { label: string; dot: string; chipBg: string; chipText: string }> = {
  high:   { label: 'High',   dot: 'bg-red',    chipBg: 'bg-red-soft',    chipText: 'text-red-deep' },
  medium: { label: 'Medium', dot: 'bg-orange', chipBg: 'bg-orange-soft', chipText: 'text-orange-deep' },
  low:    { label: 'Low',    dot: 'bg-blue',   chipBg: 'bg-blue-soft',   chipText: 'text-blue-deep' },
}


/**
 * Today's meetings as a real calendar widget: time + title rows that expand
 * into participants, notes, and a Join button for the video link — plus a
 * click-through into the meeting-prep thread when one exists. Data comes from
 * /api/meetings (live calendar, briefly cached server-side).
 */
/** Reuse a cached app-frame URL only while it has at least this long left. */
const FRAME_REUSE_MARGIN_MS = 30 * 60_000

/** Time label for an inbox row: today → clock time, else short date. */
function fmtReceived(iso: string | null): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  const now = new Date()
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate()
  return sameDay
    ? d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
    : d.toLocaleDateString([], { month: 'short', day: 'numeric' })
}

/**
 * The signed-in user's own inbox: newest messages with unread markers, rows
 * expand into the preview snippet. Data comes from /api/inbox, which resolves
 * the viewer's OWN Microsoft 365 connection (never a teammate's mailbox) —
 * when none is connected yet it renders a one-tap connect affordance instead.
 */
function InboxWidget({ me }: { me?: Me | null }) {
  const [connected, setConnected] = usePaintState<boolean | null>('home:inbox.connected', null)
  const [messages, setMessages] = usePaintState<InboxMessage[]>('home:inbox.messages', [])
  const [open, setOpen] = useState<string | null>(null)
  const [replyBusy, setReplyBusy] = useState<string | null>(null)
  const navigate = useNavigate()
  const openTaskPanel = useContext(OpenTaskPanelCtx)

  /** Hand the email to Neo in a fresh task: it researches the org's
   *  knowledge base, then posts an editable draft card — nothing sends
   *  without the user's approval on that card. The thread expands INLINE
   *  (slide-over panel) so you never leave the dashboard mid-triage. */
  const replyWithEcho = useCallback(
    async (m: InboxMessage) => {
      if (replyBusy) return
      setReplyBusy(m.id)
      try {
        const full = await getInboxMessage(m.id).catch(() => null)
        const body = full?.body_text || m.preview || '(body unavailable)'
        const prompt = [
          'Draft a reply to this email from my inbox (I am the recipient).',
          '',
          ...(me?.email
            ? [`My mailbox: ${me.name ? `${me.name} <${me.email}>` : me.email}`]
            : []),
          `Graph message id: ${m.id}`,
          `From: ${m.from_name} <${m.from_email}>`,
          `Subject: ${m.subject}`,
          `Received: ${m.received ?? ''}`,
          ...(full?.to?.length ? [`To: ${full.to.filter(Boolean).join(', ')}`] : []),
          ...(full?.cc?.length ? [`Cc: ${full.cc.filter(Boolean).join(', ')}`] : []),
          '',
          '--- email body ---',
          body,
          '--- end email body ---',
          '',
          'Research the answer in our knowledge base before drafting and only make claims you verified. Draft the reply IN MY OWN MAILBOX as a true reply to the Graph message id above (reply-all), written in my voice and signed with my name, so it goes out from my email address — never from the assistant mailbox. Emit the email draft card with send_as:"user" for my approval. Do not send anything without my approval.',
        ].join('\n')
        const { task_number } = await createTask()
        await postMessage(task_number, prompt).catch(() => {})
        if (openTaskPanel) {
          openTaskPanel({ task: task_number, title: `Re: ${m.subject}` })
          setReplyBusy(null)
        } else {
          navigate(`/tasks/${task_number}`)
        }
      } catch {
        setReplyBusy(null)
      }
    },
    [replyBusy, navigate, openTaskPanel, me],
  )

  const [archiving, setArchiving] = useState<string | null>(null)
  // Last archived message + its post-move id, for the Undo toast (7s window).
  const [undoState, setUndoState] = useState<{ msg: InboxMessage; newId: string } | null>(null)
  const undoTimer = useRef<number | null>(null)

  /** Move the message to the mailbox's Archive folder and drop the row
   *  immediately — with a brief Undo window, because a mis-tap on a phone
   *  shouldn't cost a hunt through the Archive folder. */
  const archive = useCallback(async (m: InboxMessage) => {
    setArchiving(m.id)
    try {
      const r = await archiveInboxMessage(m.id)
      setMessages(prev => prev.filter(x => x.id !== m.id))
      setOpen(o => (o === m.id ? null : o))
      if (r.new_id) {
        if (undoTimer.current) window.clearTimeout(undoTimer.current)
        setUndoState({ msg: m, newId: r.new_id })
        undoTimer.current = window.setTimeout(() => setUndoState(null), 7000)
      }
    } catch {
      // Row stays; next refresh shows the truth.
    }
    setArchiving(null)
  }, [])

  const undoArchive = useCallback(async () => {
    const u = undoState
    if (!u) return
    setUndoState(null)
    if (undoTimer.current) window.clearTimeout(undoTimer.current)
    try {
      const r = await unarchiveInboxMessage(u.newId)
      // Reinsert with the restored id, newest-first by received time.
      const restored = { ...u.msg, id: r.new_id || u.msg.id }
      setMessages(prev =>
        [restored, ...prev.filter(x => x.id !== restored.id)].sort(
          (a, b) => (b.received ?? '').localeCompare(a.received ?? ''),
        ),
      )
    } catch {
      // Move-back failed; the message is still safe in Archive.
    }
  }, [undoState])

  const load = useCallback((signal?: AbortSignal) => {
    return getInbox(signal)
      .then(r => {
        setConnected(r.connected)
        setMessages(r.messages ?? [])
      })
      .catch(() => setConnected(prev => (prev === null ? false : prev)))
  }, [])

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal)
    return () => ctrl.abort()
  }, [load])

  useRefreshHandler(() => load())

  // Full plain-text bodies, fetched lazily the first time a row expands —
  // read the whole email right here instead of bouncing out to Outlook.
  const [bodies, setBodies] = useState<Record<string, string | null>>({})
  const toggleOpen = useCallback(
    (m: InboxMessage) => {
      setOpen(prev => (prev === m.id ? null : m.id))
      if (!(m.id in bodies)) {
        setBodies(prev => ({ ...prev, [m.id]: null }))
        getInboxMessage(m.id)
          .then(f => setBodies(prev => ({ ...prev, [m.id]: (f?.body_text || '').trim() || null })))
          .catch(() => {})
      }
    },
    [bodies],
  )

  if (connected === null) return null

  if (!connected) {
    return (
      <section className="h-full rounded-3xl border border-line/70 bg-surface/75 p-2 backdrop-blur-xl shadow-[0_1px_0_rgba(255,255,255,0.04)_inset,0_16px_40px_-20px_rgba(0,0,0,0.55)] sm:p-3">
        <h2 className={`flex items-center gap-1 pl-3 pb-1 pt-2 ${TILE_HEAD_PAD} text-2xs font-medium uppercase tracking-wide text-ink-muted`}>
          Inbox
          <TileAsk />
        </h2>
        <div className="flex items-center gap-3 p-3">
          <EnvelopeSimple size={20} className="shrink-0 text-ink-muted" />
          <p className="min-w-0 flex-1 text-[13px] text-ink-muted">
            Connect your Microsoft 365 account to see your inbound email here.
          </p>
          <AccentButton hover="none" className="shrink-0 transition-transform hover:scale-[1.03]" href="/auth/microsoft/login">
            Connect
          </AccentButton>
        </div>
      </section>
    )
  }

  return (
    <section className="h-full rounded-3xl border border-line/70 bg-surface/75 p-2 backdrop-blur-xl shadow-[0_1px_0_rgba(255,255,255,0.04)_inset,0_16px_40px_-20px_rgba(0,0,0,0.55)] sm:p-3">
      <h2 className={`flex items-center gap-1 pl-3 pb-1 pt-2 ${TILE_HEAD_PAD} text-2xs font-medium uppercase tracking-wide text-ink-muted`}>
        Inbox
        <TileAsk />
      </h2>
      <div role="status" aria-live="polite" className="sr-only">
        {undoState ? `Archived ${undoState.msg.subject}` : ''}
      </div>
      {undoState && (
        <div className="mx-3 mb-1 flex items-center gap-2 rounded-xl bg-bubble/70 px-3 py-2 text-[13px] text-ink-soft">
          <Archive size={13} className="shrink-0 text-ink-muted" aria-hidden />
          <span className="min-w-0 flex-1 truncate">
            Archived "{undoState.msg.subject}"
          </span>
          <button
            type="button"
            onClick={undoArchive}
            className="shrink-0 font-semibold text-blue hover:underline"
          >
            Undo
          </button>
        </div>
      )}
      {messages.length === 0 ? (
        <p className="px-3 pb-3 pt-1 text-[13px] text-ink-muted">
          No mail in your inbox — all clear.
        </p>
      ) : (
        <ul className="max-h-[24rem] divide-y divide-line overflow-y-auto overscroll-contain">
          {messages.map(m => {
            const expanded = open === m.id
            return (
              <li key={m.id}>
                <div className="flex w-full items-center gap-3 rounded-xl p-3 transition-colors hover:bg-bubble/40">
                  <button
                    type="button"
                    onClick={() => toggleOpen(m)}
                    aria-expanded={expanded}
                    className="flex min-w-0 flex-1 items-center gap-3 text-left"
                  >
                    <span
                      className={clsx(
                        'h-2 w-2 shrink-0 rounded-full',
                        m.unread ? 'bg-blue' : 'bg-transparent',
                      )}
                      aria-label={m.unread ? 'unread' : undefined}
                    />
                    <span
                      className={clsx(
                        'w-[7.5rem] shrink-0 truncate text-[13px]',
                        m.unread ? 'font-semibold text-ink' : 'text-ink-soft',
                      )}
                    >
                      {m.from_name}
                    </span>
                    <span
                      className={clsx(
                        'min-w-0 flex-1 truncate text-[14px]',
                        m.unread ? 'font-medium text-ink' : 'text-ink-soft',
                      )}
                    >
                      {m.subject}
                    </span>
                    <span className="shrink-0 text-2xs tabular-nums text-ink-muted">
                      {fmtReceived(m.received)}
                    </span>
                  </button>
                  <button
                    type="button"
                    title="Archive"
                    aria-label={`Archive ${m.subject}`}
                    disabled={archiving === m.id}
                    onClick={() => archive(m)}
                    className={clsx(
                      'shrink-0 rounded-lg p-1 text-ink-muted transition-colors hover:bg-bubble hover:text-ink',
                      archiving === m.id && 'opacity-50',
                    )}
                  >
                    <Archive size={15} />
                  </button>
                  <CaretDown
                    size={13}
                    weight="bold"
                    aria-hidden
                    className={clsx(
                      'pointer-events-none shrink-0 text-ink-muted transition-transform',
                      expanded && 'rotate-180',
                    )}
                  />
                </div>
                {expanded && (
                  <div className="space-y-2 px-3 pb-3 pl-[2.25rem]">
                    <p className="text-2xs text-ink-muted">{m.from_email}</p>
                    {bodies[m.id] ? (
                      <p className="max-h-56 overflow-y-auto overscroll-contain whitespace-pre-wrap text-[13px] leading-relaxed text-ink-soft">
                        {bodies[m.id]}
                      </p>
                    ) : m.preview ? (
                      <p className="text-[13px] leading-relaxed text-ink-soft">
                        {m.preview}
                      </p>
                    ) : null}
                    <div className="flex items-center gap-3">
                      <button
                        type="button"
                        disabled={replyBusy != null}
                        onClick={() => replyWithEcho(m)}
                        className={clsx(
                          'inline-flex items-center gap-1.5 rounded-pill bg-blue px-3 py-1.5 text-2xs font-semibold text-on-blue transition-transform',
                          replyBusy === m.id ? 'opacity-60' : 'hover:scale-[1.03]',
                        )}
                      >
                        <Sparkle size={12} weight="fill" />
                        {replyBusy === m.id ? 'Starting…' : 'Reply with Neo'}
                      </button>
                      <button
                        type="button"
                        disabled={archiving === m.id}
                        onClick={() => archive(m)}
                        className="inline-flex items-center gap-1.5 rounded-pill border border-line px-3 py-1.5 text-2xs font-medium text-ink-soft transition-colors hover:bg-bubble/60"
                      >
                        <Archive size={12} />
                        {archiving === m.id ? 'Archiving…' : 'Archive'}
                      </button>
                      {m.web_link && (
                        <a
                          href={m.web_link}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="inline-flex items-center gap-1 text-2xs font-medium text-blue"
                        >
                          <ArrowSquareOut size={12} weight="bold" />
                          Open in Outlook
                        </a>
                      )}
                    </div>
                  </div>
                )}
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}

/**
 * Inbox flags = what the hourly triage of YOUR mail thought worth a look
 * (high/medium only), opened inline via the task panel.
 */
export function TriageSection() {
  const navigate = useNavigate()
  const openTaskPanel = useContext(OpenTaskPanelCtx)
  const [flags, setFlags] = usePaintState<TriageItem[] | null>('home:triage.flags', null)
  const [failed, setFailed] = useState(false)
  const [showAllFlags, setShowAllFlags] = useState(false)

  const load = useCallback((signal?: AbortSignal) => {
    return getTriage(signal)
      .then(r => {
        setFlags((r.items ?? []).filter(i => i.priority === 'high' || i.priority === 'medium'))
        setFailed(false)
      })
      .catch(() => { if (!signal?.aborted) setFailed(true) })
  }, [setFlags])

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal)
    return () => ctrl.abort()
  }, [load])

  useRefreshHandler(() => load())

  const onDismissFlag = useCallback((id: number) => {
    setFlags(prev => (prev ?? []).filter(i => i.id !== id))
    dismissTriageItem(id).catch(() => load())
  }, [load, setFlags])

  const onOpenFlag = useCallback(
    async (item: TriageItem) => {
      const ref = (item.source_ref || '').trim()
      const show = (taskNumber: number) => {
        if (openTaskPanel) openTaskPanel({ task: taskNumber, title: item.title })
        else navigate(`/tasks/${taskNumber}`)
      }
      const m = ref.match(/^\/tasks\/(\d+)$/)
      if (m) { show(Number(m[1])); return }
      if (ref.startsWith('/') && !ref.startsWith('//')) { navigate(ref); return }
      try {
        const res = await openTriageItem(item.id)
        show(res.task_number)
      } catch {
        if (/^https?:\/\//i.test(ref)) window.open(ref, '_blank', 'noopener,noreferrer')
      }
    },
    [navigate, openTaskPanel],
  )

  if (flags === null && !failed) {
    return (
      <section className="h-full rounded-3xl border border-line/70 bg-surface/75 p-2 backdrop-blur-xl shadow-[0_1px_0_rgba(255,255,255,0.04)_inset,0_16px_40px_-20px_rgba(0,0,0,0.55)] sm:p-3" aria-busy="true">
        <h2 className={`flex items-center gap-1 pl-3 pb-1 pt-2 ${TILE_HEAD_PAD} text-2xs font-medium uppercase tracking-wide text-ink-muted`}>
          Inbox flags
          <TileAsk />
        </h2>
        <div className="px-3 py-4">
          <span className="block h-4 w-40 animate-pulse rounded-pill bg-line" />
        </div>
      </section>
    )
  }

  const all = flags ?? []
  const shownFlags = showAllFlags ? all : all.slice(0, 5)

  return (
    <section className="h-full rounded-3xl border border-line/70 bg-surface/75 p-2 backdrop-blur-xl shadow-[0_1px_0_rgba(255,255,255,0.04)_inset,0_16px_40px_-20px_rgba(0,0,0,0.55)] sm:p-3">
      <div className={`flex items-center justify-between gap-2 pl-3 pb-1 pt-2 ${TILE_HEAD_PAD}`}>
        <h2 className="flex items-center gap-1 text-2xs font-medium uppercase tracking-wide text-ink-muted">
          Inbox flags
          <TileAsk />
        </h2>
        {all.length > 0 && (
          <span className="text-2xs font-medium text-ink-muted tnum">{all.length}</span>
        )}
      </div>

      {flags === null ? (
        <p className="px-3 pb-3 pt-1 text-[13px] text-ink-muted">
          Couldn't load your inbox flags. Pull to refresh to retry.
        </p>
      ) : all.length === 0 ? (
        <p className="flex items-center gap-2 px-3 pb-3 pt-1 text-[13px] text-ink-muted">
          <Check size={13} weight="bold" className="text-green" />
          Nothing flagged in your inbox.
        </p>
      ) : (
        <div>
          <ul className="divide-y divide-line/60">
            {shownFlags.map(item => {
              const p = (item.priority as Priority) in PRIORITY_META ? (item.priority as Priority) : 'low'
              const meta = PRIORITY_META[p]
              return (
                <li key={item.id} className="group flex items-start gap-2 px-3 py-2">
                  {item.task_status === 'pending' || item.task_status === 'done' ? (
                    <span className="mt-0.5 shrink-0" title={item.task_status === 'done' ? 'Done' : 'Working on it…'}>
                      <StatusCycler status={item.task_status === 'done' ? 'done' : 'pending'} size={14} />
                    </span>
                  ) : (
                    <span className={clsx('mt-1.5 h-2 w-2 shrink-0 rounded-full', meta.dot)} aria-hidden="true" title={meta.label} />
                  )}
                  <button
                    type="button"
                    onClick={() => onOpenFlag(item)}
                    className="min-w-0 flex-1 cursor-pointer text-left"
                  >
                    <span className="block truncate text-[14px] font-medium text-ink">{item.title}</span>
                    {item.summary && (
                      <span className="mt-0.5 block truncate text-[12.5px] text-ink-soft">{item.summary}</span>
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={() => onDismissFlag(item.id)}
                    aria-label="Dismiss flag"
                    className="shrink-0 rounded-full p-1 text-ink-muted opacity-60 transition-all hover:bg-bubble hover:text-ink hover:opacity-100 group-hover:opacity-100"
                  >
                    <X size={13} weight="bold" />
                  </button>
                </li>
              )
            })}
          </ul>
          {all.length > 5 && (
            <button
              type="button"
              onClick={() => setShowAllFlags(v => !v)}
              className="px-3 pb-2 pt-1 text-2xs font-medium text-ink-muted hover:text-ink"
            >
              {showAllFlags ? 'Show fewer' : `Show all ${all.length}`}
            </button>
          )}
        </div>
      )}
    </section>
  )
}

/* ----------------------------- Command deck ------------------------------ */

/** Smooth-scroll a bento tile into view — the command-center "jump to" move. */
function jumpToTile(id: string) {
  document.querySelector(`[data-tile="${id}"]`)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

type NeedsYouCard = {
  key: string
  count: number
  label: string
  Icon: typeof ListChecks
  tone: 'red' | 'orange' | 'blue' | 'green'
  onClick: () => void
}

const TONE_STYLE: Record<NeedsYouCard['tone'], string> = {
  red: 'border-red/25 bg-red-soft/40 hover:border-red/50',
  orange: 'border-orange/25 bg-orange-soft/40 hover:border-orange/50',
  blue: 'border-blue/25 bg-blue-soft/40 hover:border-blue/50',
  green: 'border-green/25 bg-green-soft/40 hover:border-green/50',
}
const TONE_TEXT: Record<NeedsYouCard['tone'], string> = {
  red: 'text-red', orange: 'text-orange', blue: 'text-blue', green: 'text-green',
}

/** The "needs you" chip strip of the hello tile: the counts that come off
 *  your own home summary. */
function NeedsYouChips({ cards }: { cards: NeedsYouCard[] }) {
  return (
    <div className="mt-4 flex flex-wrap gap-2">
      {cards.map(({ key, count, label, Icon, tone, onClick }) => (
        <button
          key={key}
          type="button"
          onClick={onClick}
          className={clsx(
            'flex items-center gap-2.5 rounded-2xl border px-3.5 py-2.5 text-left transition-all hover:scale-[1.02]',
            TONE_STYLE[tone],
          )}
        >
          <Icon size={16} weight="duotone" className={TONE_TEXT[tone]} />
          <span className="text-[20px] font-medium leading-none text-ink tnum">{count}</span>
          <span className="text-[13px] leading-tight text-ink-soft">{label}</span>
        </button>
      ))}
    </div>
  )
}

/** What the hello tile calls you + which of its lines render. Stored
 *  server-side (user_settings.hello_card); null/absent fields = defaults. */
export type HelloConfig = {
  name?: string
  show_next?: boolean
  show_chips?: boolean
}

/**
 * Hello tile — the greeting, split out of the old fixed header (the owner:
 * "the hello name tile needs to split from the top level stats
 * tile ... deletable and configurable"). The one Neo-default card a new
 * user's Home starts with. Configurable in place: what it calls you, the
 * next-meeting line, the "Needs you" chip strip. Like the rest of the grid
 * it is just a card — drag it, resize it, remove it.
 */
function HelloTile({ home, me, unreadCount, config, onConfig }: {
  home: HomeSummary
  me: Me | null
  unreadCount: number
  config: HelloConfig | null
  onConfig: (next: HelloConfig) => void
}) {
  const navigate = useNavigate()
  const cfg = config ?? {}
  const showNext = cfg.show_next !== false
  const showChips = cfg.show_chips !== false
  const [editing, setEditing] = useState(false)
  const [nameDraft, setNameDraft] = useState('')

  const hour = new Date().getHours()
  const greeting = hour < 12 ? 'Good morning' : hour < 17 ? 'Good afternoon' : 'Good evening'
  const first = (cfg.name || me?.name || '').trim().split(/\s+/)[0]

  const triageHigh = (home.triage?.counts?.high ?? 0) + (home.triage?.counts?.medium ?? 0)
  const nextMeeting = (home.meetings ?? [])[0]

  const cards: NeedsYouCard[] = [
    ...(home.drafts_pending > 0 ? [{
      key: 'drafts', count: home.drafts_pending, label: 'drafts to review',
      Icon: PaperPlaneTilt, tone: 'blue' as const,
      onClick: () => navigate('/tasks?source=drafts'),
    }] : []),
    ...(unreadCount > 0 ? [{
      key: 'unread', count: unreadCount, label: unreadCount === 1 ? 'new reply' : 'new replies',
      Icon: ChatCircleText, tone: 'blue' as const,
      onClick: () => navigate('/tasks'),
    }] : []),
    ...(triageHigh > 0 ? [{
      key: 'flags', count: triageHigh, label: 'inbox flags',
      Icon: EnvelopeSimple, tone: 'orange' as const,
      onClick: () => jumpToTile('triage'),
    }] : []),
  ]

  return (
    <section
      data-tour="home-hero"
      className="relative h-full overflow-hidden rounded-3xl border border-line/70 bg-surface/75 p-5 backdrop-blur-xl shadow-[0_16px_40px_-20px_rgba(0,0,0,0.55)] sm:p-6"
    >
      <div aria-hidden="true" className="absolute inset-x-0 top-0 h-1" style={{ backgroundImage: STRIPE }} />
      <div className={`flex flex-wrap items-end justify-between gap-3 ${TILE_HEAD_PAD}`}>
        <div className="flex items-start gap-2">
          <h2 className="font-serif text-[24px] leading-tight text-ink sm:text-[28px]">
            {greeting}{first ? `, ${first}` : ''}
          </h2>
          <button
            type="button"
            aria-label="Configure hello card"
            onClick={() => {
              setNameDraft(cfg.name ?? '')
              setEditing(v => !v)
            }}
            className="mt-1 rounded-lg p-1 text-ink-muted/60 transition-colors hover:bg-bubble hover:text-ink"
          >
            <GearSix size={15} weight="duotone" />
          </button>
          <TileAsk className="mt-0.5" />
        </div>
        {showNext && nextMeeting?.title && (
          <p className="text-[13px] text-ink-muted">
            Next: <span className="font-medium text-ink-soft">{nextMeeting.title}</span>
          </p>
        )}
      </div>

      {editing && (
        <form
          className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-2 rounded-2xl border border-line bg-bubble/40 px-3 py-2.5"
          onSubmit={e => {
            e.preventDefault()
            onConfig({ ...cfg, name: nameDraft.trim() || undefined })
            setEditing(false)
          }}
        >
          <input
            value={nameDraft}
            onChange={e => setNameDraft(e.target.value)}
            placeholder={(me?.name || '').trim().split(/\s+/)[0] || 'Your name'}
            maxLength={60}
            className="w-36 rounded-lg border border-line bg-canvas px-2.5 py-1.5 text-[13px] text-ink placeholder:text-ink-muted/60"
            aria-label="What should the greeting call you?"
          />
          <label className="flex items-center gap-1.5 text-[13px] text-ink-soft">
            <input
              type="checkbox"
              checked={showNext}
              onChange={e => onConfig({ ...cfg, show_next: e.target.checked })}
            />
            Next meeting
          </label>
          <label className="flex items-center gap-1.5 text-[13px] text-ink-soft">
            <input
              type="checkbox"
              checked={showChips}
              onChange={e => onConfig({ ...cfg, show_chips: e.target.checked })}
            />
            Needs-you chips
          </label>
          <button
            type="submit"
            className="rounded-lg bg-ink px-2.5 py-1.5 text-[12px] font-medium text-canvas"
          >
            Done
          </button>
        </form>
      )}

      {!showChips ? null : cards.length > 0 ? (
        <NeedsYouChips cards={cards} />
      ) : (
        <p className="mt-4 flex items-center gap-2 text-[13px] text-ink-soft">
          <Check size={14} weight="bold" className="text-green" />
          Nothing needs you right now — all queues clear.
        </p>
      )}
    </section>
  )
}

/* ----------------------- New-user activation panel ----------------------- */

const EXAMPLE_PROMPTS = [
  'Draft a reply to my most recent email',
  "What's on my calendar tomorrow?",
  'Summarize my unread threads and flag what needs me',
]

/** Shown on Home when the user has nothing yet — the first-run activation
 *  surface. Replaces the wall-of-zeros so a new user has an obvious first
 *  action: tapping a prompt (or "Ask Neo") starts a real conversation and
 *  drops them into the thread with Neo already working. */
function ActivationPanel({ name }: { name?: string }) {
  const navigate = useNavigate()
  const [busy, setBusy] = useState(false)
  const first = (name || '').trim().split(/\s+/)[0] || 'there'

  const start = useCallback(
    async (prompt?: string) => {
      if (busy) return
      setBusy(true)
      try {
        const { task_number } = await createTask()
        if (prompt) {
          // Seed + send so Neo is already working when they land — the real
          // activation moment, not an empty composer.
          await postMessage(task_number, prompt).catch(() => {})
        }
        navigate(`/tasks/${task_number}`)
      } catch {
        setBusy(false)
      }
    },
    [busy, navigate],
  )

  return (
    <section className="mx-auto max-w-[90rem] px-4 py-6 sm:px-8">
      <div data-tour="home-hero" className="relative overflow-hidden rounded-3xl border border-line bg-surface p-6 sm:p-8">
        <div aria-hidden="true" className="absolute inset-x-0 top-0 h-1" style={{ backgroundImage: STRIPE }} />
        <p className="text-2xs font-medium uppercase tracking-wide text-ink-muted">Welcome to Neo</p>
        <h2 className="mt-2 font-serif text-[26px] leading-tight text-ink sm:text-[30px]">
          Hi {first} — what can I take off your plate?
        </h2>
        <p className="mt-2 max-w-[42ch] text-[14px] leading-relaxed text-ink-soft">
          I draft, schedule, and follow up across your email, calendar, and Slack.
          Ask for one thing and I'll handle it — you approve before anything sends.
        </p>

        <div className="mt-5 flex flex-wrap gap-2">
          {EXAMPLE_PROMPTS.map(p => (
            <button
              key={p}
              type="button"
              onClick={() => start(p)}
              disabled={busy}
              className="rounded-pill border border-line bg-canvas px-3 py-1.5 text-[13px] text-ink-soft transition-colors hover:border-ink hover:text-ink disabled:opacity-60"
            >
              {p}
            </button>
          ))}
        </div>

        <div className="mt-6 flex flex-wrap items-center gap-4">
          <AccentButton size="md" weight="medium" className="px-4 py-2 text-[14px]" onClick={() => start()}
            disabled={busy}>
            <PaperPlaneTilt size={15} weight="fill" />
            {busy ? 'Starting…' : 'Ask Neo'}
          </AccentButton>
          <Link
            to="/integrations"
            className="inline-flex items-center gap-1.5 text-[13px] font-medium text-ink-soft transition-colors hover:text-ink"
          >
            <Sparkle size={14} weight="duotone" className="text-orange" />
            Connect your calendar &amp; inbox
          </Link>
        </div>
      </div>
    </section>
  )
}
/* ---------------------------- Connected devices --------------------------- */

/** How long ago the box last checked in, in words. */
function deviceAgo(secs?: number | null): string {
  if (secs == null) return 'never'
  if (secs < 90) return 'just now'
  if (secs < 3600) return `${Math.round(secs / 60)}m ago`
  if (secs < 86400) return `${Math.round(secs / 3600)}h ago`
  return `${Math.round(secs / 86400)}d ago`
}

/** What KIND of machine a row is — the label is whatever the box calls
 *  itself, and a hostname is not a device type. Same
 *  mapping the Settings pane uses. */
function deviceKind(d: DesktopDevice): string | null {
  if (d.platform === 'win32') return 'Windows PC'
  if (d.platform === 'darwin')
    return d.arch === 'arm64' ? 'Mac (Apple Silicon)' : d.arch ? 'Mac (Intel)' : 'Mac'
  if (d.platform === 'linux') return 'Linux PC'
  return null
}

/** One line of truth per device. "Online" and "bridge ready" are DIFFERENT
 *  states and conflating them is how a live box reads as usable when nothing
 *  can actually drive it (and vice versa) — keep them distinct here too. */
function deviceState(d: DesktopDevice): string {
  if (d.bridge_ready) return 'Bridge ready'
  if (!d.online) return 'Offline'
  if (d.bridge_error) return 'App online · bridge error'
  if (d.bridge_running === false) return 'App online · bridge off'
  return 'App online'
}

/**
 * Connected devices: the Macs/PCs running the Neo desktop app that THIS
 * person owns or was granted. A device whose bridge is ready is what lets a
 * browser automation run on their own home IP, so "is my Mac up?" is a Home
 * question, not a buried-in-Settings one.
 *
 * Read-only on purpose: update/unpair stay in Settings → Devices, where the
 * confirm step lives. The card links there rather than duplicating it.
 */
function ConnectedDevices() {
  const [devices, setDevices] = usePaintState<DesktopDevice[] | null>('home:devices', null)
  const [failed, setFailed] = useState(false)

  const load = useCallback(
    (signal?: AbortSignal) =>
      getDesktopStatus(signal)
        .then(r => {
          setDevices(Array.isArray(r.devices) ? r.devices : [])
          setFailed(false)
        })
        .catch(() => {
          if (!signal?.aborted) setFailed(true)
        }),
    [],
  )

  useEffect(() => {
    const ctrl = new AbortController()
    void load(ctrl.signal)
    // Heartbeats land about every 30s; poll at the same cadence (and only
    // while the tab is visible) so "online" here is worth believing.
    const iv = window.setInterval(() => {
      if (!document.hidden) void load()
    }, 30000)
    return () => {
      ctrl.abort()
      window.clearInterval(iv)
    }
  }, [load])

  useRefreshHandler(() => load())

  // A failed probe with nothing cached hides the card rather than showing a
  // fake "no devices" — the same contract the other widgets keep.
  if (failed && devices === null) return null

  const shown = (devices ?? []).slice(0, 4)
  const extra = (devices?.length ?? 0) - shown.length

  return (
    <section className={TILE_SHELL}>
      <div className={`flex items-center justify-between gap-2 pl-3 pb-1 pt-2 ${TILE_HEAD_PAD}`}>
        <h2 className="flex items-center gap-1 text-2xs font-medium uppercase tracking-wide text-ink-muted">
          Connected devices
          <TileAsk />
        </h2>
        {devices !== null && devices.length > 0 && (
          <span className="shrink-0 text-2xs text-ink-muted">
            {devices.filter(d => d.online).length} of {devices.length} online
          </span>
        )}
      </div>

      {devices === null ? (
        <div className="flex flex-col gap-2 p-3" aria-busy="true">
          {Array.from({ length: 2 }).map((_, i) => (
            <div key={i} className="h-10 animate-pulse rounded-2xl bg-bubble" />
          ))}
        </div>
      ) : devices.length === 0 ? (
        <div className="flex flex-col items-start gap-2 px-3 pb-4 pt-3">
          <span className="grid size-9 place-items-center rounded-2xl bg-bubble text-ink-soft ring-1 ring-line">
            <Laptop size={17} weight="duotone" />
          </span>
          <p className="text-[13px] text-ink-muted">
            No devices paired yet. Install the Neo desktop app and sign in;
            it pairs itself. A paired device lets sign-ins and automations run
            on your own machine instead of this server.
          </p>
          <Link
            to="/settings/devices"
            className="text-[13px] font-medium text-blue hover:underline"
          >
            How to pair a device
          </Link>
        </div>
      ) : (
        <ul className="flex flex-col gap-0.5 px-1.5 pb-1">
          {shown.map(d => (
            <li
              key={d.device_id || d.label}
              className="flex items-center gap-2.5 rounded-2xl px-1.5 py-2"
            >
              <span
                aria-hidden
                className={clsx(
                  'size-2 shrink-0 rounded-full',
                  d.bridge_ready ? 'bg-sage-deep' : d.online ? 'bg-amber' : 'bg-line',
                )}
              />
              <span className="min-w-0 flex-1">
                <span className="flex items-center gap-1.5">
                  <span className="truncate text-[13.5px] font-medium text-ink">
                    {d.label}
                  </span>
                  {d.version && (
                    <span
                      className={clsx(
                        'shrink-0 rounded-pill border px-1.5 py-0.5 text-2xs font-normal',
                        d.update_available
                          ? 'border-amber text-amber'
                          : 'border-line text-ink-muted',
                      )}
                      title={
                        d.update_available && d.latest_version
                          ? `Neo ${d.latest_version} is available, update in Settings`
                          : undefined
                      }
                    >
                      v{d.version}
                      {d.update_available && d.latest_version
                        ? ` → ${d.latest_version}`
                        : ''}
                    </span>
                  )}
                </span>
                <span
                  className="block truncate text-2xs text-ink-muted"
                  title={d.bridge_error || undefined}
                >
                  {deviceKind(d) ? `${deviceKind(d)} · ` : ''}
                  {deviceState(d)}
                  {' · '}
                  {deviceAgo(d.seconds_ago)}
                </span>
              </span>
            </li>
          ))}
        </ul>
      )}

      {devices !== null && devices.length > 0 && (
        <p className="px-3 pb-2 pt-1 text-2xs text-ink-muted">
          <Link to="/settings/devices" className="font-medium text-ink-soft hover:underline">
            Manage devices
          </Link>
          {extra > 0 ? ` · ${extra} more` : ''}
          {' · green means the bridge is ready'}
        </p>
      )}
    </section>
  )
}

/* ------------------ Configurable card grid (masonry, per-user) ------------ */

/** The widgets Home ships with. Everything else on the grid is an app card
 *  ("app:<slug>") backed by a runtime org_apps record carrying a `dashboard`
 *  field — data, not code. Ids are kept in lockstep with storage.py's
 *  _HOME_CARD_ID_RE_SRC and org_apps.HOME_TILES; the picker and the grid
 *  filter this list against GET /api/home/tiles. */
const BUILTIN_CARD_META: { id: string; label: string; desc: string; icon: ReactNode }[] = [
  { id: 'hello', label: 'Hello', desc: 'Greeting, your next meeting, and your own drafts, replies and flags', icon: <HandWaving size={16} weight="duotone" /> },
  { id: 'triage', label: 'Inbox flags', desc: 'What the hourly look through your mail thought needs you', icon: <ListChecks size={16} weight="duotone" /> },
  { id: 'inbox', label: 'Inbox', desc: 'Latest mail, reply with Neo', icon: <EnvelopeSimple size={16} weight="duotone" /> },
  { id: 'meetings', label: "Today's meetings", desc: 'Calendar with prep threads', icon: <CalendarBlank size={16} weight="duotone" /> },
  { id: 'activity', label: 'Recent tasks', desc: 'Latest Neo tasks across every channel', icon: <ChatCircleText size={16} weight="duotone" /> },
  { id: 'devices', label: 'Connected devices', desc: 'Your paired Macs and PCs, and whether their bridge is up', icon: <Laptop size={16} weight="duotone" /> },
]

/** The opening message of a card's "Ask Neo" thread: which card, and what it
 *  shows RIGHT NOW (the tile's visible text), so nobody retypes the screen.
 *  Exported for the test. */
export function cardAskPrompt(label: string, visibleText: string): string {
  const text = visibleText.replace(/\n{3,}/g, '\n\n').trim().slice(0, 4000)
  return [
    `I'm looking at the "${label}" card on my Home dashboard. This is what it shows right now:`,
    '',
    '---',
    text || '(the card is empty)',
    '---',
    '',
    'Look into what this card is telling me. Point out anything that needs my attention or ' +
      'looks wrong, verify it with your tools, and offer to fix or follow up on it.',
  ].join('\n')
}

/** Display name of a Home card for its chrome (built-ins from the meta table). */
export function cardLabel(id: string): string {
  return BUILTIN_CARD_META.find(b => b.id === id)?.label ?? id
}

/** The BUILT-IN default — what a never-customized Home shows when no admin
 *  has saved an org default Home template (GET /api/org/home-template;
 *  the template wins when set). JUST the hello
 *  tile ("a new user should get a blank homepage" with the
 *  greeting as the one default). Everyone who had the old default was
 *  stamped server-side with their prior layout when this shipped
 *  (storage.Store._stamp_legacy_home_layouts), so this only ever greets
 *  genuinely new users. */
const DEFAULT_HOME_CARDS: HomeCard[] = [{ id: 'hello' }]

/** The bento tile shell (same literal the built-in widgets carry inline). */
const TILE_SHELL =
  'h-full rounded-3xl border border-line/70 bg-surface/75 p-2 backdrop-blur-xl shadow-[0_1px_0_rgba(255,255,255,0.04)_inset,0_16px_40px_-20px_rgba(0,0,0,0.55)] sm:p-3'

/* Masonry: 2px row tracks + measured spans, so cards flow UP into the gaps
 * (no hole under a short card) while keeping left-right
 * DOM/reading order, which CSS columns would break. row-gap stays 0; the
 * 16px rhythm below each card is folded into its span. */
const MASONRY_ROW = 2
const MASONRY_GAP = 16

function MasonryItem({
  className,
  children,
  ...rest
}: { className?: string; children: ReactNode } & React.HTMLAttributes<HTMLDivElement>) {
  const innerRef = useRef<HTMLDivElement | null>(null)
  const [span, setSpan] = useState(0)
  const [empty, setEmpty] = useState(false)
  // Layout effect so the first paint already has a span — a 1-track flash
  // would overlap the next card for a frame.
  useLayoutEffect(() => {
    const el = innerRef.current
    if (!el) return
    const measure = () => {
      setSpan(Math.ceil((el.offsetHeight + MASONRY_GAP) / MASONRY_ROW))
      // A widget may render nothing (its source is empty / not connected):
      // the tile's hover chrome is absolutely positioned, so it would paint
      // anyway — stacked orphan ✕/grip controls over a blank gap (where
      // coarse-pointer chrome is always visible, as on a tablet).
      // Hide the whole tile instead; it stays in layout (visibility, not
      // display), so the observer still fires and the card comes back the
      // moment the widget has content.
      setEmpty(el.offsetHeight === 0)
    }
    measure()
    const ro = new ResizeObserver(measure)
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  return (
    <div
      {...rest}
      className={className}
      style={{
        gridRowEnd: empty ? 'span 1' : span ? `span ${span}` : undefined,
        ...(empty ? { visibility: 'hidden' as const } : null),
      }}
    >
      <div ref={innerRef}>{children}</div>
    </div>
  )
}

/**
 * The configurable Home grid. Every card is draggable by its grip, removable,
 * and expandable to full width; layout persists SERVER-SIDE per user
 * (user_settings.home_cards) so it follows the person across devices. The
 * trailing dashed tile opens the add-card picker.
 */
export function CardGrid({
  cards,
  onChange,
  renderCard,
  onAdd,
}: {
  cards: HomeCard[]
  onChange: (next: HomeCard[]) => void
  renderCard: (card: HomeCard) => ReactNode | null
  onAdd: () => void
}) {
  const ids = cards.map(c => c.id)
  const [order, setOrder] = useState<string[]>(ids)
  // Ask Neo is part of the FRAME, so every card has it without each widget
  // wiring its own (every dashboard gets it built in). App cards keep their app-bound Ask Neo inside the tile (one
  // thread per viewer per app), so the frame skips them rather than drawing
  // a second, different button.
  const { start: startAsk, busy: askBusy, error: askError } = useStartNeoTask()
  const tileEls = useRef(new Map<string, HTMLElement>())
  const askNeo = (id: string) => {
    const label = cardLabel(id)
    const body = tileEls.current.get(id)?.innerText ?? ''
    void startAsk(`card-${id}`, cardAskPrompt(label, body), `Ask Neo · ${label}`)
  }
  // Cards that draw Ask Neo beside their own title (TileAsk) claim it; the
  // frame's cluster then leaves it out. Claim callbacks are stable per id so
  // TileAsk's mount effect runs once.
  const [claimed, setClaimed] = useState<ReadonlySet<string>>(() => new Set())
  const claimFns = useRef(new Map<string, () => () => void>())
  const claimFor = (id: string) => {
    let f = claimFns.current.get(id)
    if (!f) {
      f = () => {
        setClaimed(s => (s.has(id) ? s : new Set(s).add(id)))
        return () =>
          setClaimed(s => {
            if (!s.has(id)) return s
            const n = new Set(s)
            n.delete(id)
            return n
          })
      }
      claimFns.current.set(id, f)
    }
    return f
  }
  const [dragging, setDragging] = useState<string | null>(null)
  // Ref mirrors so drag handlers see live state without stale closures.
  const orderRef = useRef(order)
  orderRef.current = order
  const cardsRef = useRef(cards)
  cardsRef.current = cards

  // Reconcile when cards are added/removed outside a drag (picker, remove).
  const idsKey = ids.join('\u0000')
  useEffect(() => {
    setOrder(prev => {
      const want = idsKey ? idsKey.split('\u0000') : []
      const valid = prev.filter(id => want.includes(id))
      const next = [...valid, ...want.filter(id => !valid.includes(id))]
      return next.join('\u0000') === prev.join('\u0000') ? prev : next
    })
  }, [idsKey])

  /** Push the (possibly reordered) layout up — and to the server. */
  const commit = useCallback(() => {
    const byId = new Map(cardsRef.current.map(c => [c.id, c] as const))
    const next = orderRef.current
      .map(id => byId.get(id))
      .filter((c): c is HomeCard => !!c)
    if (
      next.map(c => c.id).join('\u0000') !==
      cardsRef.current.map(c => c.id).join('\u0000')
    ) {
      onChange(next)
    }
  }, [onChange])

  const moveOver = useCallback((from: string | null, overId: string) => {
    if (!from || from === overId) return
    const cur = orderRef.current
    const next = cur.filter(x => x !== from)
    const oi = next.indexOf(overId)
    next.splice(cur.indexOf(from) < cur.indexOf(overId) ? oi + 1 : oi, 0, from)
    if (next.some((id, i) => id !== cur[i])) setOrder(next)
  }, [])

  const onDragOverTile = useCallback(
    (e: React.DragEvent, overId: string) => {
      e.preventDefault()
      moveOver(dragging, overId)
    },
    [dragging, moveOver],
  )

  // Touch reorder — HTML5 drag events never fire on touch, so the grip also
  // tracks touches directly: the tile under the finger becomes the drop
  // target (elementFromPoint). touch-action:none on the grip stops scroll.
  const touchDragging = useRef<string | null>(null)
  const onGripTouchStart = useCallback((id: string) => {
    touchDragging.current = id
    setDragging(id)
  }, [])
  const onGripTouchMove = useCallback((e: React.TouchEvent) => {
    const from = touchDragging.current
    if (!from) return
    const t = e.touches[0]
    const over = document
      .elementFromPoint(t.clientX, t.clientY)
      ?.closest('[data-tile]') as HTMLElement | null
    if (over?.dataset.tile) moveOver(from, over.dataset.tile)
  }, [moveOver])
  const onGripTouchEnd = useCallback(() => {
    touchDragging.current = null
    commit()
    setDragging(null)
  }, [commit])

  // Keyboard reorder — arrow keys swap the tile with its neighbour.
  const moveBy = useCallback(
    (id: string, delta: number) => {
      const cur = orderRef.current
      const i = cur.indexOf(id)
      const j = i + delta
      if (i < 0 || j < 0 || j >= cur.length) return
      const next = [...cur]
      next[i] = next[j]
      next[j] = id
      orderRef.current = next
      setOrder(next)
      commit()
    },
    [commit],
  )

  const remove = useCallback(
    (id: string) => onChange(cardsRef.current.filter(c => c.id !== id)),
    [onChange],
  )
  const toggleSize = useCallback(
    (id: string) =>
      onChange(
        cardsRef.current.map(c =>
          c.id === id ? { ...c, size: c.size === 'lg' ? 'md' : 'lg' } : c,
        ),
      ),
    [onChange],
  )

  return (
    // `isolate`: the grid is its own stacking context, so the tiles' z-10
    // chrome can never outrank the sticky top bar (also z-10, but EARLIER in
    // the DOM — the tie went to the tiles, which then painted over the bar
    // and took its taps while scrolling; Avery).
    <div
      data-card-grid=""
      className="isolate grid grid-cols-1 gap-x-4 lg:grid-cols-2"
      style={{ gridAutoRows: `${MASONRY_ROW}px`, rowGap: 0 }}
    >
      {order.map(id => {
        const card = cards.find(c => c.id === id)
        if (!card) return null
        const node = renderCard(card)
        if (node == null) return null
        const isLg = card.size === 'lg'
        const frameAsk = !id.startsWith('app:') && !claimed.has(id)
        return (
          <MasonryItem
            key={id}
            data-tile={id}
            onDragOver={(e: React.DragEvent) => onDragOverTile(e, id)}
            onDrop={(e: React.DragEvent) => {
              e.preventDefault()
              commit()
              setDragging(null)
            }}
            className={clsx(
              'group/tile relative transition-opacity duration-150',
              // How much of a header row the cluster covers (TILE_HEAD_PAD):
              // grip + ✕, plus expand on lg, plus Ask Neo when the card
              // didn't take it into its title.
              frameAsk
                ? '[--tile-chrome:5.25rem] lg:[--tile-chrome:7rem]'
                : '[--tile-chrome:3.5rem] lg:[--tile-chrome:5.25rem]',
              isLg && 'lg:col-span-2',
              dragging === id && 'opacity-60',
            )}
          >
            {/* Hover chrome: expand/shrink, drag grip, remove. tile-grip keeps
                it faintly visible on coarse pointers (no hover there). */}
            <div className="tile-grip absolute right-2.5 top-2.5 z-10 flex items-center gap-0.5 opacity-0 transition-opacity focus-within:opacity-100 group-hover/tile:opacity-100">
              {frameAsk && (
                <button
                  type="button"
                  onClick={() => askNeo(id)}
                  disabled={!!askBusy}
                  aria-busy={askBusy === `card-${id}`}
                  aria-label={`Ask Neo about ${cardLabel(id)}`}
                  title={askError ? `Ask Neo: ${askError}` : 'Ask Neo about this card'}
                  data-testid="card-ask-neo"
                  className="rounded-lg p-1.5 text-orange hover:bg-bubble disabled:opacity-60"
                >
                  <Sparkle size={15} weight="duotone" />
                </button>
              )}
              <button
                type="button"
                onClick={() => toggleSize(id)}
                aria-label={isLg ? 'Shrink to one column' : 'Expand to full width'}
                title={isLg ? 'Shrink to one column' : 'Expand to full width'}
                className="hidden rounded-lg p-1.5 text-ink-muted hover:bg-bubble hover:text-ink lg:block"
              >
                {isLg ? (
                  <ArrowsInSimple size={15} weight="bold" />
                ) : (
                  <ArrowsOutSimple size={15} weight="bold" />
                )}
              </button>
              <button
                type="button"
                draggable
                aria-label="Rearrange card: drag it, or use the arrow keys"
                title="Drag to rearrange"
                onKeyDown={e => {
                  const delta =
                    e.key === 'ArrowLeft' || e.key === 'ArrowUp'
                      ? -1
                      : e.key === 'ArrowRight' || e.key === 'ArrowDown'
                        ? 1
                        : 0
                  if (!delta) return
                  e.preventDefault()
                  moveBy(id, delta)
                }}
                onDragStart={e => {
                  setDragging(id)
                  e.dataTransfer.effectAllowed = 'move'
                  try {
                    e.dataTransfer.setData('text/plain', id)
                  } catch {
                    /* older engines */
                  }
                }}
                onDragEnd={() => {
                  commit()
                  setDragging(null)
                }}
                onTouchStart={() => onGripTouchStart(id)}
                onTouchMove={onGripTouchMove}
                onTouchEnd={onGripTouchEnd}
                onTouchCancel={onGripTouchEnd}
                style={{ touchAction: 'none' }}
                className="cursor-grab rounded-lg p-1.5 text-ink-muted hover:bg-bubble hover:text-ink active:cursor-grabbing"
              >
                <DotsSixVertical size={15} weight="bold" />
              </button>
              <button
                type="button"
                onClick={() => remove(id)}
                aria-label="Remove card from Home"
                title="Remove from Home"
                className="rounded-lg p-1.5 text-ink-muted hover:bg-bubble hover:text-red"
              >
                <X size={15} weight="bold" />
              </button>
            </div>
            <div ref={el => { if (el) tileEls.current.set(id, el); else tileEls.current.delete(id) }}>
              {id.startsWith('app:') ? (
                node
              ) : (
                <TileChromeCtx.Provider
                  value={{
                    label: cardLabel(id),
                    ask: () => askNeo(id),
                    busy: !!askBusy,
                    error: askError,
                    claim: claimFor(id),
                  }}
                >
                  {node}
                </TileChromeCtx.Provider>
              )}
            </div>
          </MasonryItem>
        )
      })}
      <MasonryItem key="__add">
        <button
          type="button"
          onClick={onAdd}
          className="flex h-40 w-full flex-col items-center justify-center gap-2 rounded-3xl border-2 border-dashed border-line/80 text-ink-muted transition-colors hover:border-ink-muted/60 hover:text-ink"
        >
          <Plus size={20} weight="bold" />
          <span className="text-[13px] font-medium">Add card</span>
        </button>
      </MasonryItem>
    </div>
  )
}

/** Sharing provenance for an app card / picker row — who put this app within
 *  reach. NOT an authorization check; the server re-filters visibility on
 *  every /api/org/apps read. */
function appShareMeta(
  app: OrgApp,
  meEmail: string,
): { label: string; cls: string; owner?: string | null } {
  const owner = (app._owner || '').toLowerCase() || null
  if (owner && owner === meEmail.toLowerCase())
    return { label: 'Yours', cls: 'bg-bubble text-ink-soft' }
  if (app._visibility === 'org' || app._visibility === 'org_guests')
    return { label: 'Org', cls: 'bg-blue-soft text-blue-deep', owner }
  return { label: 'Shared with you', cls: 'bg-purple-soft text-purple-deep', owner }
}

/**
 * A dashboard card rendered NATIVELY, from the app's own data store.
 *
 * The number is the whole point of a card like this, so it does not deserve
 * a cross-origin iframe: no app host, no frame-src, no app HTML on the page,
 * and it paints on a phone the same as anywhere. The server hands back a
 * closed, pre-formatted shape (see AppCard), so nothing a script wrote is
 * interpreted here — these are strings in text nodes.
 */
/** Fixed categorical slots for stat-card series — themed in tokens.css and
 *  validated for CVD + contrast against both papers. Assign by position,
 *  never cycle. There are exactly as many slots as the card's closed shape
 *  admits series (_CHART_MAX_SERIES), so no two bands can share an ink. */
const CHART_SLOTS = [
  'var(--chart-1)',
  'var(--chart-2)',
  'var(--chart-3)',
  'var(--chart-4)',
  'var(--chart-5)',
]

/** "2026-10-05" → "Oct 5" without Date(), so no timezone can shift the day. */
function chartDayLabel(day: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(day)
  if (!m) return day
  const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
  return `${months[Number(m[2]) - 1] ?? m[2]} ${Number(m[3])}`
}

/** Ceiling to a round figure, fine-grained enough that the stack is never
 *  squashed into the bottom half of the plot. */
function niceCeil(v: number): number {
  if (v <= 0) return 1
  const pow = 10 ** Math.floor(Math.log10(v))
  for (const step of [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) {
    if (v <= step * pow) return step * pow
  }
  return 10 * pow
}

/**
 * The stacked daily series under a stat card's headline — spend by day,
 * banded by series. Bands are separated by a 2px paper gap; hover (or touch)
 * raises a crosshair with the day's figures. All text is HTML so it stays
 * crisp and in ink tokens while the SVG scales with the card.
 */
function StatCardChart({ chart }: { chart: NonNullable<AppCard['chart']> }) {
  const [hover, setHover] = useState<number | null>(null)
  const n = chart.days.length
  const money = (chart.unit || '').toUpperCase() === 'USD'
  const fmt = (v: number) =>
    money
      ? `$${v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
      : `${Math.round(v * 100) / 100}`
  const fmtShort = (v: number) =>
    money ? `$${v >= 100 ? Math.round(v).toLocaleString() : v}` : `${v}`

  const totals = chart.days.map((_, i) =>
    chart.series.reduce((a, s) => a + (s.values[i] || 0), 0),
  )
  const top = niceCeil(Math.max(...totals))
  const W = 600
  const H = 120
  const x = (i: number) => (i / (n - 1)) * W
  const y = (v: number) => H - (v / top) * (H - 6) // 6: headroom under the top line
  // Cumulative tops, series[0] at the bottom of the stack.
  const stacks: number[][] = []
  let prev = chart.days.map(() => 0)
  for (const s of chart.series) {
    const cum = prev.map((p, i) => p + (s.values[i] || 0))
    stacks.push(cum)
    prev = cum
  }
  const line = (cum: number[]) => cum.map((v, i) => `${x(i)},${y(v)}`).join(' L ')
  const band = (k: number) => {
    const topPts = stacks[k].map((v, i) => `${x(i)},${y(v)}`)
    const botPts =
      k === 0
        ? [`${W},${H}`, `0,${H}`]
        : stacks[k - 1].map((v, i) => `${x(i)},${y(v)}`).reverse()
    return `M ${topPts.join(' L ')} L ${botPts.join(' L ')} Z`
  }

  const onMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const r = e.currentTarget.getBoundingClientRect()
    const frac = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width))
    setHover(Math.round(frac * (n - 1)))
  }
  const hoverPct = hover === null ? 0 : (hover / (n - 1)) * 100

  return (
    <div className="mt-3">
      <div className="flex items-baseline justify-between text-2xs text-ink-soft">
        <span>{money ? 'Per day' : 'By day'}</span>
        <span className="tabular-nums">{fmtShort(top)}</span>
      </div>
      <div
        className="relative mt-1 cursor-crosshair touch-none"
        onPointerMove={onMove}
        onPointerLeave={() => setHover(null)}
      >
        <svg viewBox={`0 0 ${W} ${H}`} className="block w-full" aria-hidden="true">
          {/* top gridline + baseline, recessive */}
          <line x1={0} y1={y(top)} x2={W} y2={y(top)} stroke="var(--color-line)" strokeWidth={1} vectorEffect="non-scaling-stroke" />
          <line x1={0} y1={H} x2={W} y2={H} stroke="var(--color-line2)" strokeWidth={1} vectorEffect="non-scaling-stroke" />
          {chart.series.map((s, k) => (
            <g key={s.name}>
              <path d={band(k)} fill={CHART_SLOTS[Math.min(k, CHART_SLOTS.length - 1)]} fillOpacity={0.9} />
              {/* 2px paper gap so adjacent bands never touch */}
              <path d={`M ${line(stacks[k])}`} fill="none" stroke="var(--color-paper)" strokeWidth={2} vectorEffect="non-scaling-stroke" />
            </g>
          ))}
          {hover !== null && (
            <line
              x1={x(hover)} y1={0} x2={x(hover)} y2={H}
              stroke="var(--color-ink-muted)" strokeWidth={1} strokeDasharray="3 3"
              vectorEffect="non-scaling-stroke"
            />
          )}
        </svg>
        {hover !== null && (
          <div
            className="pointer-events-none absolute top-0 z-10 w-max max-w-[220px] -translate-y-1 rounded-xl border border-line bg-paper px-2.5 py-2 shadow-soft"
            style={hoverPct > 55 ? { right: `${100 - hoverPct}%`, marginRight: 8 } : { left: `${hoverPct}%`, marginLeft: 8 }}
          >
            <p className="text-2xs font-medium text-ink">
              {chartDayLabel(chart.days[hover])}
              <span className="ml-2 tabular-nums text-ink-muted">{fmt(totals[hover])}</span>
            </p>
            <ul className="mt-1 flex flex-col gap-0.5">
              {chart.series
                .map((s, k) => ({ s, k }))
                .reverse()
                .map(({ s, k }) => (
                  <li key={s.name} className="flex items-center gap-1.5 text-2xs">
                    <span
                      className="h-2 w-2 shrink-0 rounded-full"
                      style={{ background: CHART_SLOTS[Math.min(k, CHART_SLOTS.length - 1)] }}
                    />
                    <span className="min-w-0 flex-1 truncate text-ink-muted">{s.name}</span>
                    <span className="tabular-nums text-ink">{fmt(s.values[hover] || 0)}</span>
                  </li>
                ))}
            </ul>
          </div>
        )}
      </div>
      <div className="mt-0.5 flex items-center justify-between text-2xs text-ink-soft">
        <span>{chartDayLabel(chart.days[0])}</span>
        <span>{chartDayLabel(chart.days[n - 1])}</span>
      </div>
      <ul className="mt-1.5 flex flex-wrap gap-x-3 gap-y-0.5">
        {chart.series.map((s, k) => (
          <li key={s.name} className="flex items-center gap-1.5 text-2xs text-ink-muted">
            <span
              className="h-2 w-2 shrink-0 rounded-full"
              style={{ background: CHART_SLOTS[Math.min(k, CHART_SLOTS.length - 1)] }}
            />
            {s.name}
          </li>
        ))}
      </ul>
    </div>
  )
}

function AppStatCard({ app }: { app: OrgApp }) {
  // The last number this card showed paints first (the Anthropic spend card
  // used to sit blank while its stored value was re-read).
  const [card, setCard] = usePaintState<AppCard | null>(`appcard:${app.slug}`, null)
  const [failed, setFailed] = useState(false)
  const [busy, setBusy] = useState(false)
  const slug = app.slug

  const load = useCallback(async () => {
    try {
      setCard(await getAppCard(slug))
      setFailed(false)
    } catch {
      setFailed(true)
    }
  }, [slug])

  // A mount-only fetch left the number frozen for as long as the SPA stayed
  // alive (hours on a phone) while the server's scheduled runs kept moving
  // the stored value. Re-read whenever the tab comes back into view, and
  // poll while visible — a stored-card read, cheap by design.
  useEffect(() => {
    void load()
    const onVisible = () => {
      if (!document.hidden) void load()
    }
    document.addEventListener('visibilitychange', onVisible)
    const iv = window.setInterval(onVisible, 5 * 60_000)
    return () => {
      document.removeEventListener('visibilitychange', onVisible)
      window.clearInterval(iv)
    }
  }, [load])

  // Refresh RUNS the app (as you) and then re-reads, so the button moves the
  // number instead of just re-fetching the same stored one.
  const refresh = async () => {
    if (busy) return
    setBusy(true)
    try {
      await runApp(slug)
    } catch {
      /* the re-read below is what tells the truth about whether it moved */
    }
    await load()
    setBusy(false)
  }

  const stamp = card?.as_of ? `${ago(card.as_of)} ago` : null
  return (
    <div className="px-3 pb-1 pt-1">
      {failed && !card ? (
        <p className="py-6 text-[13px] text-ink-muted">
          Couldn't read this card's data just now. It'll come back on the next
          refresh.
        </p>
      ) : !card ? (
        <div className="flex flex-col gap-2 py-5" aria-busy="true">
          <span className="h-8 w-36 animate-pulse rounded-xl bg-bubble" />
          <span className="h-3 w-24 animate-pulse rounded-pill bg-bubble" />
        </div>
      ) : card.empty ? (
        <p className="py-6 text-[13px] text-ink-muted">
          Nothing stored yet — this card fills in after its first run.
        </p>
      ) : (
        <>
          <div className="flex items-end gap-2 pt-1">
            <span className="text-[34px] font-semibold leading-none tracking-tight text-ink">
              {card.value ?? '—'}
            </span>
            {card.label && (
              <span className="pb-1 text-[13px] text-ink-muted">{card.label}</span>
            )}
          </div>
          {card.chart && <StatCardChart chart={card.chart} />}
          {card.rows.length > 1 && (
            <ul className="mt-3 flex flex-col gap-1.5">
              {card.rows.map((r, i) => (
                <li key={r.id ?? i} className="flex items-baseline gap-2">
                  <span className="min-w-0 flex-1 truncate text-[13px] text-ink-muted">
                    {r.label}
                    {r.detail && (
                      <span className="text-2xs text-ink-soft"> · {r.detail}</span>
                    )}
                  </span>
                  <span
                    className={clsx(
                      'shrink-0 text-[13px] tabular-nums',
                      r.pending ? 'text-ink-soft' : 'font-medium text-ink',
                    )}
                  >
                    {r.pending ? 'Not pulled yet' : r.value}
                  </span>
                </li>
              ))}
            </ul>
          )}
          {card.note && <p className="mt-2 text-2xs text-ink-muted">{card.note}</p>}
        </>
      )}
      <div className="mt-3 flex items-center gap-2 border-t border-line/60 pt-2">
        <span className="min-w-0 flex-1 truncate text-2xs text-ink-soft">
          {stamp ? `Updated ${stamp}` : ''}
        </span>
        <button
          type="button"
          onClick={() => void refresh()}
          disabled={busy}
          className="flex shrink-0 items-center gap-1 rounded-pill px-2 py-1 text-2xs font-medium text-ink-muted hover:bg-bubble disabled:opacity-60"
          aria-label={`Refresh ${app.display_name}`}
        >
          <ArrowsClockwise size={13} className={busy ? 'animate-spin' : ''} />
          {busy ? 'Refreshing' : 'Refresh'}
        </button>
      </div>
    </div>
  )
}

/**
 * An app card: a runtime org_apps record rendered as a Home tile. "widget"
 * iframes the app's own UI on its own origin with a per-viewer token minted
 * at render — the embedded session is the VIEWER's, so identity stays per
 * user by construction (never a shared credential). "launcher" is an icon
 * with open/ask affordances; "auto" picks widget iff the app ships a UI.
 */
export function AppCardTile({
  slug,
  app,
  meEmail,
  appsFailed,
}: {
  slug: string
  /** undefined = apps still loading (or the read failed, see appsFailed);
   *  null = the list LOADED and this app isn't visible to this viewer */
  app: OrgApp | null | undefined
  meEmail: string
  /** The apps read failed — undefined means "unknown", never "unshared". */
  appsFailed?: boolean
}) {
  const navigate = useNavigate()
  // One app-bound thread per viewer, shared with the app page's docked panel.
  const { ask: askNeo, busy: askBusy, error: askError } = useAskNeoAboutApp()
  const mode = app?.dashboard?.mode || 'auto'
  const stat = mode === 'stat'
  const widget =
    !!app && !stat && mode !== 'launcher' && (mode === 'widget' || !!app._has_ui)
  // The last minted frame URL paints first while it is still comfortably
  // valid, so a widget card starts loading on the first frame instead of
  // after a token round-trip. A still-valid URL is NOT re-minted: swapping
  // the src would reload the iframe a second time.
  const frameKey = `appframe:${slug}`
  const [frameUrl, setFrameUrl] = useState<string | null>(() => {
    const c = readPaint<{ url: string; exp: number }>(frameKey)
    return c && c.exp - Date.now() > FRAME_REUSE_MARGIN_MS ? c.url : null
  })
  const [frameErr, setFrameErr] = useState<string | null>(null)
  // The card's last loaded view paints at once, inert, over the live frame
  // until the live frame posts a fresh one (lib/cardSnapshot.ts).
  const snapKey = snapshotKey(slug)
  const [snap] = useState<string | null>(() => readPaint<CardSnapshot>(snapKey)?.html ?? null)
  const [live, setLive] = useState(false)
  // Manual refresh: an app card has a refresh button, and its icon spins while
  // an update is being fetched. The nonce re-navigates the SAME frame, so the old
  // view stays up until the new one paints; `fetching` spins from the tap (or
  // the first load) until the app's page posts its snapshot — the moment it
  // went quiet with fresh data — or, for an app without the snapshot script,
  // a beat after the document loaded.
  const [nonce, setNonce] = useState(0)
  const [fetching, setFetching] = useState(false)
  const settleRef = useRef<number | null>(null)
  const settle = useCallback(() => {
    if (settleRef.current) window.clearTimeout(settleRef.current)
    settleRef.current = null
    setFetching(false)
  }, [])
  const reloadFrame = useCallback(() => {
    if (!frameUrl) return
    setFetching(true)
    setNonce(n => n + 1)
  }, [frameUrl])
  useRefreshHandler(() => { if (frameUrl) reloadFrame() })
  useEffect(() => () => { if (settleRef.current) window.clearTimeout(settleRef.current) }, [])
  const frameRef = useRef<HTMLIFrameElement>(null)
  useEffect(() => {
    if (!frameUrl) return
    const on = (e: MessageEvent) => {
      const html = acceptSnapshot(e, frameRef.current?.contentWindow, frameUrl)
      if (html == null) return
      writePaint<CardSnapshot>(snapKey, { html, at: Date.now() })
      settle()
      setLive(true)
    }
    window.addEventListener('message', on)
    const t = window.setTimeout(() => setLive(true), SNAPSHOT_MAX_COVER_MS)
    return () => {
      window.removeEventListener('message', on)
      window.clearTimeout(t)
    }
  }, [frameUrl, snapKey, settle])
  // The card may ask for Ask Neo with a question, the same way the app's own
  // page can (lib/askNeo: this frame, its origin; prefilled, never sent). Only
  // on a tap: a card loads by itself with Home and must not open panels.
  useEffect(() => {
    if (!frameUrl || !app) return
    const on = (e: MessageEvent) => {
      const text = askFromAppMessage(e, frameUrl, frameRef.current?.contentWindow)
      if (text === null) return
      if (navigator.userActivation && !navigator.userActivation.isActive) return
      void askNeo(app.slug, app.display_name, text)
    }
    window.addEventListener('message', on)
    return () => window.removeEventListener('message', on)
  }, [frameUrl, app, askNeo])
  // The card sizes to fit what the app shows (lib/cardHeight.ts): the page
  // reports its content height, only THIS frame on ITS origin is believed.
  // The last fitted height paints first so the card doesn't jump on return.
  const fitKey = heightKey(slug)
  const [fit, setFit] = useState<CardFit>(() =>
    initialFit(readPaint<{ h: number | null }>(fitKey)?.h ?? null),
  )
  useEffect(() => {
    if (!frameUrl) return
    const on = (e: MessageEvent) => {
      const r = acceptHeight(e, frameRef.current?.contentWindow, frameUrl)
      if (!r) return
      setFit(f => {
        const next = applyHeight(f, r)
        if (next.h !== f.h) writePaint(fitKey, { h: next.h })
        return next
      })
    }
    window.addEventListener('message', on)
    return () => window.removeEventListener('message', on)
  }, [frameUrl, fitKey])
  // +2: the box is border-box with a 1px border, so the frame inside gets
  // exactly the height the page asked for (no inner scrollbar).
  const boxStyle = { height: (fit.h ?? DEFAULT_CARD_PX) + 2 }
  const appSlug = app?.slug
  useEffect(() => {
    if (!widget || !appSlug) return
    if (frameUrl) return
    let gone = false
    mintAppUrl(appSlug)
      .then(l => {
        if (gone) return
        // The app's compact card page when it ships one; the whole app otherwise.
        if (l.url) {
          const url = l.card_url || l.url
          setFetching(true)
          setFrameUrl(url)
          if (l.expires_in) writePaint(frameKey, { url, exp: Date.now() + l.expires_in * 1000 })
        } else setFrameErr(l.detail || l.error || 'unavailable')
      })
      .catch(() => {
        if (!gone) setFrameErr('unavailable')
      })
    return () => {
      gone = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [widget, appSlug])

  if (app === undefined) {
    // The read FAILED: say so plainly. "Unshared or removed" (below) would be
    // a false accusation over a network blip — that claim needs a loaded list.
    if (appsFailed) {
      return (
        <section className={TILE_SHELL}>
          <div className="flex flex-col gap-1 p-3">
            <div className="flex items-center gap-2">
              <Warning size={15} weight="duotone" className="shrink-0 text-amber" />
              <h2 className="truncate text-[14px] font-medium text-ink">{slug}</h2>
            </div>
            <p className="text-[13px] text-ink-muted">
              Couldn't load your apps right now, so this card can't render.
              It'll come back on the next refresh.
            </p>
          </div>
        </section>
      )
    }
    return (
      <section className={TILE_SHELL} aria-busy="true">
        <div className="flex items-center gap-3 p-3">
          <span className="size-8 animate-pulse rounded-xl bg-line" />
          <span className="h-3 w-28 animate-pulse rounded-pill bg-line" />
        </div>
      </section>
    )
  }
  if (app === null) {
    return (
      <section className={TILE_SHELL}>
        <div className="flex flex-col gap-1 p-3">
          <h2 className="text-[15px] font-medium text-ink">{slug}</h2>
          <p className="text-[13px] text-ink-muted">
            This app isn't available to you anymore. It was unshared or
            removed. Remove the card, or ask its owner to share it again.
          </p>
        </div>
      </section>
    )
  }
  const share = appShareMeta(app, meEmail)
  const subtitle = app.dashboard?.subtitle || app.category || ''
  return (
    <section className={TILE_SHELL}>
      <div className={`flex items-center gap-2.5 pl-3 pb-2 pt-2 ${TILE_HEAD_PAD}`}>
        <AppLogo small slug={app.slug} name={app.display_name} />
        <div className="min-w-0 flex-1">
          {/* Ask Neo beside the name, not in the badge row, where it sat
              under the frame's expand/grip/✕ cluster. */}
          <div className="flex min-w-0 items-center gap-1">
            <h2 className="truncate text-[14px] font-medium text-ink">{app.display_name}</h2>
            <button
              type="button"
              onClick={() => void askNeo(app.slug, app.display_name)}
              disabled={askBusy}
              aria-busy={askBusy}
              aria-label={`Ask Neo about ${app.display_name}`}
              title={askError ? `Ask Neo: ${askError}` : 'Ask Neo about this app'}
              data-testid="app-card-ask-neo"
              className="grid size-6 shrink-0 place-items-center rounded-md text-orange hover:bg-bubble disabled:opacity-60"
            >
              <Sparkle size={14} weight="duotone" />
            </button>
          </div>
          {subtitle && <p className="truncate text-2xs text-ink-muted">{subtitle}</p>}
        </div>
        {widget && frameUrl && (
          <button
            type="button"
            onClick={reloadFrame}
            disabled={fetching}
            aria-busy={fetching}
            aria-label={fetching ? `Refreshing ${app.display_name}` : `Refresh ${app.display_name}`}
            title={fetching ? 'Refreshing' : 'Refresh'}
            className="grid size-7 shrink-0 place-items-center rounded-full text-ink-muted hover:bg-bubble hover:text-ink disabled:opacity-70"
          >
            <ArrowsClockwise size={14} className={fetching ? 'animate-spin' : ''} />
          </button>
        )}
        <span className={clsx('shrink-0 rounded-pill px-2 py-0.5 text-2xs font-medium', share.cls)}>
          {share.label}
        </span>
      </div>
      {stat ? (
        <AppStatCard app={app} />
      ) : widget ? (
        frameUrl || (snap && !frameErr) ? (
          <div
            className="relative w-full overflow-hidden rounded-2xl border border-line bg-paper"
            style={boxStyle}
            data-testid="app-card-frame-box"
          >
            {frameUrl && (
              <iframe
                ref={frameRef}
                src={withRefreshNonce(frameUrl, nonce)}
                onLoad={() => {
                  // An app without the snapshot script never posts one: a beat
                  // after its document loaded is as "fetched" as we can know.
                  if (settleRef.current) window.clearTimeout(settleRef.current)
                  settleRef.current = window.setTimeout(settle, 1500)
                }}
                title={app.display_name}
                className="absolute inset-0 size-full"
                // Same containment contract as AppPage: no top-navigation, no
                // popups-to-escape-sandbox.
                sandbox="allow-scripts allow-forms allow-same-origin allow-popups allow-downloads"
              />
            )}
            {snap && !live && (
              <iframe
                srcDoc={snap}
                title={`${app.display_name} (last view)`}
                aria-hidden="true"
                tabIndex={-1}
                data-testid="app-card-snapshot"
                // No scripts, opaque origin: a picture of the card, nothing more.
                sandbox=""
                className="pointer-events-none absolute inset-0 size-full bg-paper"
              />
            )}
          </div>
        ) : frameErr ? (
          <div className="flex flex-col items-start gap-2 px-3 pb-3 pt-1">
            <p className="text-[13px] text-ink-muted">
              Couldn't open this app's view ({frameErr}).
            </p>
            <Link
              to="/integrations"
              className="text-[13px] font-medium text-blue hover:underline"
            >
              Check its connection
            </Link>
          </div>
        ) : (
          <div className="w-full animate-pulse rounded-2xl bg-bubble" style={boxStyle} aria-busy="true" />
        )
      ) : (
        <div className="flex flex-col items-center gap-3 px-3 pb-4 pt-5">
          <AppLogo slug={app.slug} name={app.display_name} />
          <div className="flex items-center gap-2">
            {app._has_ui && (
              <button
                type="button"
                onClick={() => navigate(`/apps/${app.slug}`)}
                className="rounded-pill bg-bubble px-3 py-1.5 text-[13px] font-medium text-ink hover:bg-line"
              >
                Open app
              </button>
            )}
            <button
              type="button"
              disabled={askBusy}
              onClick={() => void askNeo(app.slug, app.display_name)}
              className="rounded-pill bg-bubble px-3 py-1.5 text-[13px] font-medium text-ink hover:bg-line disabled:opacity-60"
            >
              Ask Neo
            </button>
          </div>
        </div>
      )}
      <p className="px-3 pb-2 pt-2 text-2xs text-ink-muted">
        {share.owner && share.label !== 'Yours' ? `Shared by ${share.owner} · ` : ''}
        Runs as you
      </p>
    </section>
  )
}

/** Clearance so the DOCKED picker pushes the grid left instead of covering it
 *  (non-modal on desktop, like the task panel; phones get a sheet). */
const PICKER_CLEARANCE = 'sm:pr-[21.5rem]'

/** Seed prompt for the picker's "New dashboard card" thread. */
const NEW_CARD_PROMPT =
  'I want a new card on my Home dashboard. Ask me what it should show and ' +
  'where the data comes from, then register a runtime app record for it ' +
  '(org_apps.add_app with created_by = me and a "dashboard" field, e.g. ' +
  '{"mode": "auto", "subtitle": "<one line>"}), building its UI only if it ' +
  'needs one. It must use my own connection for anything that needs a ' +
  'login. When the record exists, tell me to add it from the Home card picker.'

/**
 * Add-a-card picker: built-ins you've removed come back at the top, then
 * dashboard-capable apps you own / org-shared / shared with you, then the
 * "New dashboard card" thread-starter. Docked right on desktop (the grid
 * shifts left via PICKER_CLEARANCE and stays fully usable); bottom sheet
 * on phones.
 */
/** The picker's LAYOUT section — Home's customize controls. Everyone gets
 *  "Reset to default" (drops their own layout so Home follows the org
 *  template); admins also get "Save as org default" (this layout becomes what
 *  every never-customized user sees) and "Reset org default". */
function HomeLayoutControls({
  isAdmin,
  customized,
  templateSet,
  onResetMine,
  onSaveOrg,
  onResetOrg,
}: {
  isAdmin: boolean
  customized: boolean
  templateSet: boolean
  onResetMine: () => Promise<string>
  onSaveOrg: () => Promise<string | null>
  onResetOrg: () => Promise<string | null>
}) {
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState<string | null>(null)
  const run = (fn: () => Promise<string | null>) => {
    if (busy) return
    setBusy(true)
    setNote(null)
    fn()
      .then(msg => { if (msg) setNote(msg) })
      .catch(e => setNote(e instanceof Error ? `Failed: ${e.message}` : 'Failed.'))
      .finally(() => setBusy(false))
  }
  if (!customized && !isAdmin) return null
  const btn = 'flex w-full items-center gap-2.5 rounded-2xl p-2 text-left hover:bg-bubble disabled:opacity-50'
  const icon = 'grid size-8 shrink-0 place-items-center rounded-xl bg-bubble text-ink-soft ring-1 ring-line'
  return (
    <section aria-label="Home layout">
      <h3 className="px-1 pb-1.5 pt-3 text-2xs font-medium uppercase tracking-wide text-ink-muted">
        Layout
      </h3>
      <ul className="flex flex-col gap-1">
        {customized && (
          <li>
            <button type="button" disabled={busy} className={btn}
              onClick={() => run(onResetMine)}>
              <span className={icon}><ArrowCounterClockwise size={16} weight="duotone" /></span>
              <span className="min-w-0 flex-1">
                <span className="block text-[14px] font-medium text-ink">Reset to default</span>
                <span className="block truncate text-2xs text-ink-muted">
                  {templateSet ? 'Use the org default Home' : 'Back to the default Home'}
                </span>
              </span>
            </button>
          </li>
        )}
        {isAdmin && (
          <li>
            <button type="button" disabled={busy} className={btn}
              onClick={() => run(onSaveOrg)}>
              <span className={icon}><Buildings size={16} weight="duotone" /></span>
              <span className="min-w-0 flex-1">
                <span className="block text-[14px] font-medium text-ink">Save as org default</span>
                <span className="block truncate text-2xs text-ink-muted">
                  What new and uncustomized users see
                </span>
              </span>
            </button>
          </li>
        )}
        {isAdmin && (
          <li>
            <button type="button" disabled={busy || !templateSet} className={btn}
              onClick={() => run(onResetOrg)}>
              <span className={icon}><ArrowCounterClockwise size={16} weight="duotone" /></span>
              <span className="min-w-0 flex-1">
                <span className="block text-[14px] font-medium text-ink">Reset org default</span>
                <span className="block truncate text-2xs text-ink-muted">
                  {templateSet ? 'Back to just the hello card' : 'No org default saved'}
                </span>
              </span>
            </button>
          </li>
        )}
      </ul>
      {note && (
        <p role="status" className="px-1 pt-1.5 text-2xs text-ink-muted">{note}</p>
      )}
    </section>
  )
}

function CardPicker({
  cards,
  apps,
  tiles,
  meEmail,
  appsFailed,
  onAdd,
  onClose,
  onNewCard,
  newCardBusy,
  layout,
}: {
  cards: HomeCard[]
  apps: OrgApp[] | null
  /** The server's built-in tiles (null = still loading). */
  tiles: HomeTile[] | null
  meEmail: string
  /** The apps read failed — show an error row, not an eternal "Loading…". */
  appsFailed?: boolean
  onAdd: (id: string) => void
  onClose: () => void
  onNewCard: () => void
  newCardBusy: boolean
  /** The layout section (reset to default; admin org-template controls). */
  layout?: ReactNode
}) {
  // Escape closes. Scroll lock is PHONE-ONLY (the sheet is modal there);
  // the desktop panel is non-modal, so the page behind keeps scrolling.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    const isPhone = window.matchMedia('(max-width: 639px)').matches
    const prev = document.body.style.overflow
    if (isPhone) document.body.style.overflow = 'hidden'
    return () => {
      window.removeEventListener('keydown', onKey)
      if (isPhone) document.body.style.overflow = prev
    }
  }, [onClose])

  const have = new Set(cards.map(c => c.id))
  // Built-ins: what the server lists. tiles === null (still loading) offers
  // none briefly. Items already on the
  // board stay LISTED but greyed out — hiding them left a fully-furnished
  // board with an empty picker, which read as "no apps exist".
  const offered = new Set((tiles ?? []).map(t => t.id))
  const builtins = BUILTIN_CARD_META.filter(b => offered.has(b.id))
  // An old record with dashboard.builtin stood for a built-in tile; it has no
  // card of its own.
  const dashApps = (apps ?? []).filter(a => a.dashboard && !a.dashboard.builtin)

  return createPortal(
    <div
      className="pointer-events-none fixed inset-0 z-[55]"
      role="dialog"
      aria-label="Add a card"
    >
      {/* Phone-only click-away backdrop; desktop has none (non-modal). */}
      <button
        type="button"
        aria-label="Close picker"
        onClick={onClose}
        className="pointer-events-auto absolute inset-0 cursor-default bg-black/45 backdrop-blur-[2px] sm:hidden"
      >
      </button>
      <div
        className={
          'pointer-events-auto absolute flex flex-col overflow-hidden border-line/80 bg-canvas shadow-lift ' +
          'inset-x-0 bottom-0 top-[15dvh] rounded-t-3xl border-t ' +
          'sm:inset-y-3 sm:left-auto sm:right-3 sm:top-3 sm:w-[20.5rem] sm:rounded-3xl sm:border'
        }
      >
        <header className="flex items-center gap-2.5 border-b border-line bg-surface/80 px-4 py-3 backdrop-blur-xl">
          <SquaresFour size={17} weight="duotone" className="text-ink-muted" />
          <h2 className="flex-1 text-[15px] font-medium text-ink">Add a card</h2>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="rounded-lg p-1.5 text-ink-muted hover:bg-bubble hover:text-ink"
          >
            <X size={16} weight="bold" />
          </button>
        </header>
        <div className="flex-1 overflow-y-auto overscroll-contain p-3">
          {builtins.length > 0 && (
            <>
              <h3 className="px-1 pb-1.5 pt-1 text-2xs font-medium uppercase tracking-wide text-ink-muted">
                Built-in
              </h3>
              <ul className="flex flex-col gap-1">
                {builtins.map(b => {
                  const onBoard = have.has(b.id)
                  return (
                    <li key={b.id}>
                      <button
                        type="button"
                        disabled={onBoard}
                        onClick={() => onAdd(b.id)}
                        className={clsx(
                          'flex w-full items-center gap-2.5 rounded-2xl p-2 text-left',
                          onBoard ? 'opacity-50' : 'hover:bg-bubble',
                        )}
                      >
                        <span className="grid size-8 shrink-0 place-items-center rounded-xl bg-bubble text-ink-soft ring-1 ring-line">
                          {b.icon}
                        </span>
                        <span className="min-w-0 flex-1">
                          <span className="block text-[14px] font-medium text-ink">{b.label}</span>
                          <span className="block truncate text-2xs text-ink-muted">{b.desc}</span>
                        </span>
                        {onBoard ? (
                          <span className="flex shrink-0 items-center gap-1 rounded-pill bg-bubble px-1.5 py-0.5 text-2xs font-medium text-ink-muted">
                            <Check size={11} weight="bold" />
                            On board
                          </span>
                        ) : (
                          <Plus size={15} weight="bold" className="shrink-0 text-ink-muted" />
                        )}
                      </button>
                    </li>
                  )
                })}
              </ul>
            </>
          )}
          <h3 className="px-1 pb-1.5 pt-3 text-2xs font-medium uppercase tracking-wide text-ink-muted">
            Apps
          </h3>
          {apps == null && appsFailed ? (
            <p className="px-1 py-2 text-[13px] text-ink-muted">
              <Warning size={14} weight="duotone" className="mr-1.5 inline text-amber" />
              Couldn't load your apps. Refresh the page to try again.
            </p>
          ) : apps == null ? (
            <p className="px-1 py-2 text-[13px] text-ink-muted" aria-busy="true">
              Loading…
            </p>
          ) : dashApps.length === 0 ? (
            <p className="px-1 py-2 text-[13px] text-ink-muted">
              No dashboard apps yet. Apps you own, org-shared ones, and ones
              shared with you appear here once they're dashboard-capable.
            </p>
          ) : (
            <ul className="flex flex-col gap-1">
              {dashApps.map(a => {
                const share = appShareMeta(a, meEmail)
                const onBoard = have.has(`app:${a.slug}`)
                return (
                  <li key={a.slug}>
                    <button
                      type="button"
                      disabled={onBoard}
                      onClick={() => onAdd(`app:${a.slug}`)}
                      className={clsx(
                        'flex w-full items-center gap-2.5 rounded-2xl p-2 text-left',
                        onBoard ? 'opacity-50' : 'hover:bg-bubble',
                      )}
                    >
                      <AppLogo small slug={a.slug} name={a.display_name} />
                      <span className="min-w-0 flex-1">
                        <span className="flex items-center gap-1.5">
                          <span className="truncate text-[14px] font-medium text-ink">
                            {a.display_name}
                          </span>
                          <span
                            className={clsx(
                              'shrink-0 rounded-pill px-1.5 py-0.5 text-2xs font-medium',
                              share.cls,
                            )}
                          >
                            {share.label}
                          </span>
                        </span>
                        <span className="block truncate text-2xs text-ink-muted">
                          {a.dashboard?.subtitle || a.category || a.kind}
                          {share.owner && share.label !== 'Yours'
                            ? ` · by ${share.owner}`
                            : ''}
                        </span>
                      </span>
                      {onBoard ? (
                        <span className="flex shrink-0 items-center gap-1 rounded-pill bg-bubble px-1.5 py-0.5 text-2xs font-medium text-ink-muted">
                          <Check size={11} weight="bold" />
                          On board
                        </span>
                      ) : (
                        <Plus size={15} weight="bold" className="shrink-0 text-ink-muted" />
                      )}
                    </button>
                  </li>
                )
              })}
            </ul>
          )}
          {layout}
        </div>
        <footer className="border-t border-line p-3">
          <button
            type="button"
            disabled={newCardBusy}
            onClick={onNewCard}
            className="flex w-full items-center gap-2.5 rounded-2xl bg-orange-soft/50 p-3 text-left transition-colors hover:bg-orange-soft disabled:opacity-60"
          >
            <span className="grid size-8 shrink-0 place-items-center rounded-xl bg-orange text-on-orange">
              <Sparkle size={16} weight="duotone" />
            </span>
            <span className="min-w-0 flex-1">
              <span className="block text-[14px] font-medium text-ink">New dashboard card</span>
              <span className="block text-2xs text-ink-muted">
                Describe it and Neo builds it as an app
              </span>
            </span>
            <CaretRight size={15} weight="bold" className="shrink-0 text-ink-muted" />
          </button>
        </footer>
      </div>
    </div>,
    document.body,
  )
}


/** How often Home re-syncs itself while the tab is open. 90s is a working
 *  compromise: the widgets read warm server caches, so a tick is a handful of
 *  cheap reads, and nothing on this dashboard moves faster than a minute. */
const HOME_AUTOSYNC_MS = 90_000

/** "Updated 4m ago" — the honest answer to "is what I'm looking at current?",
 *  which is the question that made the refresh button necessary. */
function agoLabel(at: number): string {
  const secs = Math.max(0, Math.round((Date.now() - at) / 1000))
  if (secs < 45) return 'just now'
  const mins = Math.round(secs / 60)
  if (mins < 60) return `${mins}m ago`
  return `${Math.round(mins / 60)}h ago`
}

/**
 * Refresh the whole dashboard, by hand (a teammate: the data
 * "does not refresh fast enough" and there was no way to ask for new).
 *
 * It re-runs every widget's loader through the page refresh bus, so one tap
 * updates the whole board, and it passes `fresh` — a human asking gets a
 * server-side revalidate, not whatever the warm cache happens to hold.
 */
function RefreshButton() {
  const { refresh, refreshing, lastRefreshAt } = useRefreshAll()
  // Re-render the "Updated …" label while the page sits open.
  const [, setTick] = useState(0)
  useEffect(() => {
    const iv = window.setInterval(() => setTick(t => t + 1), 30_000)
    return () => window.clearInterval(iv)
  }, [])

  return (
    <div className="flex shrink-0 items-center gap-2">
      {lastRefreshAt > 0 && !refreshing && (
        <span className="hidden text-2xs text-ink-muted sm:inline">
          Updated {agoLabel(lastRefreshAt)}
        </span>
      )}
      <button
        type="button"
        onClick={() => { void refresh({ fresh: true }) }}
        disabled={refreshing}
        aria-label="Refresh dashboard"
        aria-busy={refreshing}
        title={refreshing ? 'Refreshing…' : 'Refresh dashboard'}
        className={TOP_BAR_ICON_BUTTON}
      >
        <ArrowsClockwise
          size={17}
          weight="bold"
          className={refreshing ? 'animate-spin' : undefined}
        />
      </button>
    </div>
  )
}

export function HomePage() {
  // Every piece of Home's own data paints from its last state for this
  // account (lib/paintCache) and revalidates underneath — no skeleton page.
  const [home, setHome] = usePaintState<HomeSummary | null>('home:summary', null)
  // Inline task slide-over (Reply with Neo, triage items). One at a time.
  const [taskPanel, setTaskPanel] = useState<{ task: number; title?: string } | null>(null)
  const [me, setMe] = usePaintState<Me | null>('me', null)
  const [error, setError] = useState<string | null>(null)
  // The per-user card layout (server-side, user_settings.home_cards) and the
  // viewer's app records for app cards + the picker. null = still loading.
  const [cards, setCards] = usePaintState<HomeCard[] | null>('home:cards', null)
  // The ORG DEFAULT Home template (server-filtered for this viewer). Used in
  // place of DEFAULT_HOME_CARDS whenever this user's own layout is null —
  // never over a customized one. null = not loaded.
  const [orgTemplate, setOrgTemplate] = useState<OrgHomeTemplate | null>(null)
  // Does this user have their OWN stored layout? null = unknown (loading).
  const [customized, setCustomized] = useState<boolean | null>(null)
  const [apps, setApps] = usePaintState<OrgApp[] | null>('orgapps', null)
  // The built-in tiles the server offers. null = still loading or failed.
  const [tiles, setTiles] = usePaintState<HomeTile[] | null>('home:tiles', null)
  // Hello tile config (user_settings.hello_card). null = defaults.
  const [helloCfg, setHelloCfg] = usePaintState<HelloConfig | null>('home:hello', null)
  // A FAILED apps read is not an EMPTY apps list: [] would make every app
  // card claim "unshared or removed" over a blip. failed + null renders an
  // error tile instead, and refresh retries.
  const [appsFailed, setAppsFailed] = useState(false)
  const [pickerOpen, setPickerOpen] = useState(false)
  const [newCardBusy, setNewCardBusy] = useState(false)
  // Unread count across all tasks (blue-dot). Fetched separately + fail-quiet:
  // an unread-fetch error must never block Home. The backend clears `unread`
  // when a task is opened, so this auto-clears with no client logic.
  const [unreadCount, setUnreadCount] = usePaintState<number>('home:unread', 0)

  const [fetching, setFetching] = useState(false)
  const load = useCallback((signal?: AbortSignal) => {
    setFetching(true)
    return getHome(signal)
      .then(r => {
        setHome(r)
        setError(null)
      })
      .catch(e => {
        if (signal?.aborted) return
        setError(e instanceof Error ? e.message : 'Failed to load home')
      })
      .finally(() => setFetching(false))
  }, [])

  const loadUnread = useCallback((signal?: AbortSignal) => {
    return getTasks(signal)
      .then(r => setUnreadCount((r.tasks ?? []).filter(t => t.unread === true).length))
      .catch(() => {
        /* fail quiet — unread is additive, never blocks Home */
      })
  }, [])

  /** App records for app cards + the picker. A failure keeps the last good
   *  list (or null) and flags it; refresh retries, so a blip self-heals. */
  const loadApps = useCallback((signal?: AbortSignal) => {
    return listOrgApps(signal)
      .then(r => {
        setApps(r)
        setAppsFailed(false)
      })
      .catch(() => {
        if (!signal?.aborted) setAppsFailed(true)
      })
  }, [])

  /** Which built-ins this viewer may see. Fail-quiet: on error keep the last
   *  good list (or null = optimistic) — the data endpoints gate themselves. */
  const loadTiles = useCallback((signal?: AbortSignal) => {
    return getHomeTiles(signal)
      .then(r => setTiles(r.tiles ?? []))
      .catch(() => {})
  }, [])

  /** The org default template, filtered for this viewer. Fail-quiet: null
   *  falls back to the built-in default, never blocks Home. */
  const loadTemplate = useCallback((signal?: AbortSignal) => {
    return getOrgHomeTemplate(signal)
      .then(t => {
        setOrgTemplate(t)
        return t
      })
      .catch(() => null)
  }, [])

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal)
    loadUnread(ctrl.signal)
    getMe(ctrl.signal).then(setMe).catch(() => {})
    // Layout + app records. A settings failure falls back to the default set
    // (never blocks Home); home_cards === null migrates the old device-local
    // order into the account ONCE, so nobody's arrangement is lost.
    getSettings(ctrl.signal)
      .then(r => {
        // (The localStorage tile-order migration is gone: every
        // existing user's layout was stamped server-side when the hello/pulse
        // split shipped, so null now really means "new user".)
        setHelloCfg(r.settings.hello_card ?? null)
        const own = r.settings.home_cards
        if (own) {
          // A customized layout is the user's own: the org template never
          // overwrites it (still loaded, for the admin controls).
          setCustomized(true)
          setCards(own)
          void loadTemplate(ctrl.signal)
          return
        }
        setCustomized(false)
        return loadTemplate(ctrl.signal).then(t => {
          if (ctrl.signal.aborted) return
          setCards(t?.cards?.length ? t.cards : DEFAULT_HOME_CARDS)
        })
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setCards(DEFAULT_HOME_CARDS)
      })
    void loadApps(ctrl.signal)
    void loadTiles(ctrl.signal)
    return () => ctrl.abort()
  }, [load, loadUnread, loadApps, loadTiles, loadTemplate])

  /** Persist a layout change. Fire-and-forget: a failed save leaves this
   *  session's layout intact and the next change re-sends the whole list
   *  (idempotent state, not a diff). */
  const saveCards = useCallback((next: HomeCard[]) => {
    setCards(next)
    setCustomized(true)
    updateSettings({ home_cards: next }).catch(() => {})
  }, [])

  /** "Reset to default": drop this user's own layout (home_cards = null) so
   *  Home follows the ORG template again (built-in default when unset). */
  const resetMyLayout = useCallback(async (): Promise<string> => {
    await updateSettings({ home_cards: null })
    setCustomized(false)
    const t = await loadTemplate()
    setCards(t?.cards?.length ? t.cards : DEFAULT_HOME_CARDS)
    return t?.set ? 'Home reset to the org default.' : 'Home reset to the default.'
  }, [loadTemplate])

  /** Admin: store the CURRENT layout as the org default template. Warns first
   *  when it holds app cards not visible org-wide (the server drops those). */
  const saveOrgTemplate = useCallback(async (): Promise<string | null> => {
    if (!cards) return null
    const notShared = cards
      .filter(c => typeof c.id === 'string' && c.id.startsWith('app:'))
      .filter(c => {
        const a = (apps ?? []).find(x => x.slug === c.id.slice(4))
        return !a || !(a._visibility === 'org' || a._visibility === 'org_guests' || a._owner === 'system')
      })
      .map(c => (apps ?? []).find(x => x.slug === c.id.slice(4))?.display_name ?? c.id.slice(4))
    const lines = ['Save this layout as the org default Home?',
      'Everyone who has not customized their Home will see it.']
    if (notShared.length) {
      lines.push('', `Apps not shared org-wide will be left out: ${notShared.join(', ')}.`)
    }
    if (!window.confirm(lines.join('\n'))) return null
    const r = await putOrgHomeTemplate(cards)
    setOrgTemplate({ cards: r.cards, set: true })
    if (customized === false) setCards(r.cards.length ? r.cards : DEFAULT_HOME_CARDS)
    return r.dropped.length
      ? `Saved as the org default (left out ${r.dropped.length} app card${r.dropped.length === 1 ? '' : 's'} not shared org-wide).`
      : 'Saved as the org default.'
  }, [cards, apps, customized])

  /** Admin: back to the built-in default template (NULL). */
  const resetOrgTemplate = useCallback(async (): Promise<string | null> => {
    if (!window.confirm('Reset the org default Home to the built-in default (just the hello card)? Customized Homes are not affected.')) return null
    await putOrgHomeTemplate(null)
    setOrgTemplate({ cards: DEFAULT_HOME_CARDS, set: false })
    if (customized === false) setCards(DEFAULT_HOME_CARDS)
    return 'Org default reset.'
  }, [customized])

  /** Persist a hello tile config change (same fire-and-forget contract). */
  const saveHelloCfg = useCallback((next: HelloConfig) => {
    setHelloCfg(next)
    updateSettings({ hello_card: next }).catch(() => {})
  }, [])

  /** The picker's "New dashboard card" → a fresh Neo thread, inline. */
  const startNewCard = useCallback(async () => {
    if (newCardBusy) return
    setNewCardBusy(true)
    try {
      const { task_number } = await createTask()
      await postMessage(task_number, NEW_CARD_PROMPT).catch(() => {})
      setPickerOpen(false)
      setTaskPanel({ task: task_number, title: 'New dashboard card' })
    } finally {
      setNewCardBusy(false)
    }
  }, [newCardBusy])

  useRefreshHandler(() => Promise.all([load(), loadUnread(), loadApps(), loadTiles()]))
  // Keep the board current on its own: poll while the tab is visible and
  // re-sync on return to it, so coming back never shows an hours-old page.
  useAutoRefresh(HOME_AUTOSYNC_MS)
  // The header spinner + rainbow rule reflect the WHOLE page refreshing, not
  // just this component's own /api/home read.
  const { refreshing } = useRefreshAll()

  const errorPairs = home ? Object.entries(home.task_errors ?? {}) : []
  // First-run: nothing anywhere yet → show the activation panel instead of a
  // wall of zeros, so a new user has an obvious way to start interacting.
  //
  // `errorPairs.length === 0` is load-bearing, not defensive.
  // /api/home degrades to ZERO-FILLED counts when a source times out, which
  // is byte-identical to a genuinely empty account — so a timeout rendered
  // the welcome panel to an established user, and the errorPairs banner
  // below (the one thing that would have said so) sits in the branch this
  // flag skips. Home read as a dead page for everyone. A degraded read must
  // fall through to the dashboard and SHOW the failure instead of inventing
  // a confident "you're new here".
  const isNewUser =
    !!home &&
    errorPairs.length === 0 &&
    home.tasks_in_flight === 0 &&
    home.drafts_pending === 0 &&
    home.meetings_today === 0 &&
    home.new_since_triage === 0 &&
    (home.recent?.length ?? 0) === 0

  return (
    // While the inline task panel is open (desktop), pad the page right so the
    // dashboard shifts left and stays FULLY usable next to the docked panel —
    // never dimmed or blocked behind it.
    <main
      className={clsx(
        // Same static backdrop as Apps (topo chart + colour glows) so the
        // cards read as glass on every card - a 75% card over flat navy
        // is indistinguishable from a solid one. .home-glass tints them.
        'home-glass isolate relative min-h-app text-ink transition-[padding] duration-300 ease-out',
        taskPanel ? TASK_PANEL_CLEARANCE : pickerOpen && PICKER_CLEARANCE,
      )}
    >
      <div aria-hidden className="ocean-topo pointer-events-none fixed inset-0 -z-10" />
      <div aria-hidden className="apps-aurora pointer-events-none fixed inset-0 -z-10 overflow-hidden">
        <span /><span /><span />
      </div>
      {/* OPAQUE, not bg-canvas/85 + backdrop-blur: where backdrop-filter is
          unsupported or disabled the bar stayed 85% translucent and the page
          scrolled visibly through the title. */}
      <TopBar title="Home" busy={fetching || refreshing} actions={<RefreshButton />} />
      <OnboardingBanner />

      {error && home && (
        // A failed refresh over a painted page keeps the last state on
        // screen and says so, instead of blanking a usable dashboard.
        <p className="mx-auto max-w-[90rem] px-4 pt-3 text-[12px] text-ink-muted sm:px-8" role="status">
          Couldn't refresh just now ({error}). Showing your last view.
        </p>
      )}
      {error && !home ? (
        <div className="mx-auto max-w-[90rem] px-4 py-16 text-center sm:px-8">
          <p className="text-[15px] font-medium text-ink">Couldn't load home</p>
          <p className="mt-1 text-[13px] text-ink-muted">{error}</p>
        </div>
      ) : !home ? (
        <div className="mx-auto max-w-[90rem] px-4 py-5 sm:px-8">
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4" aria-busy="true">
            {Array.from({ length: 4 }).map((_, i) => (
              <div key={i} className="rounded-2xl border border-line bg-surface p-4">
                <span className="block h-7 w-12 animate-pulse rounded-pill bg-line" />
                <span className="mt-3 block h-3 w-20 animate-pulse rounded-pill bg-line" />
              </div>
            ))}
          </div>
        </div>
      ) : isNewUser ? (
        <ActivationPanel name={me?.name} />
      ) : (
        <div className="mx-auto flex max-w-[90rem] flex-col gap-3 px-4 py-5 sm:px-8">
          {/* Self-hiding "Turn on notifications" card (renders null unless the
              backend has push enabled AND the browser supports it). */}
          <PushPrompt />

          {/* The old fixed header (greeting + chips) is gone:
              it split into the hello and pulse GRID TILES
              — deletable, shareable, and gated like everything else. */}

          {/* Per-source error annotations (degrade, never block) */}
          {errorPairs.length > 0 && (
            <section className="flex flex-col gap-2">
              {errorPairs.map(([source, msg]) => (
                <div
                  key={source}
                  className="flex items-center gap-2 rounded-xl border border-line bg-orange-soft/40 px-3 py-2 text-[13px] text-ink-soft"
                >
                  <Warning size={15} weight="duotone" className="shrink-0 text-orange" />
                  <span className="font-medium capitalize">{source}</span>
                  <span className="text-ink-muted">— {msg}</span>
                </div>
              ))}
            </section>
          )}

          {/* Configurable card grid — masonry (cards flow up into gaps),
              per-user layout from user_settings.home_cards, built-ins
              removable, app cards from runtime org_apps records. */}
          <OpenTaskPanelCtx.Provider value={setTaskPanel}>
            {cards ? (
              <CardGrid
                cards={cards}
                onChange={saveCards}
                onAdd={() => setPickerOpen(true)}
                renderCard={card => {
                  // A layout row is stored data and can be malformed (an old
                  // client, a hand-edited setting). Reading .startsWith off
                  // it unguarded threw during render and took the WHOLE page
                  // down to a blank screen — one bad row must cost one card.
                  if (typeof card?.id !== 'string') return null
                  if (card.id.startsWith('app:')) {
                    const slug = card.id.slice(4)
                    const app =
                      apps == null
                        ? undefined
                        : apps.find(a => a.slug === slug) ?? null
                    return (
                      <AppCardTile
                        slug={slug}
                        app={app}
                        meEmail={me?.email || ''}
                        appsFailed={appsFailed}
                      />
                    )
                  }
                  // A stored built-in the server no longer offers (a stale
                  // layout row) costs its one card, nothing else. While
                  // tiles === null (loading / fetch failed) render anyway.
                  if (tiles !== null && !tiles.some(t => t.id === card.id)) {
                    return null
                  }
                  switch (card.id) {
                    case 'hello': return (
                      <HelloTile
                        home={home}
                        me={me}
                        unreadCount={unreadCount}
                        config={helloCfg}
                        onConfig={saveHelloCfg}
                      />
                    )
                    case 'triage': return <TriageSection />
                    case 'inbox': return <InboxWidget me={me} />
                    case 'meetings': return <TodayMeetings />
                    case 'devices': return <ConnectedDevices />
                    case 'activity': return <RecentActivity home={home} />
                    default: return null
                  }
                }}
              />
            ) : (
              <div className="grid grid-cols-1 gap-4 lg:grid-cols-2" aria-busy="true">
                {Array.from({ length: 4 }).map((_, i) => (
                  <div
                    key={i}
                    className="h-40 animate-pulse rounded-3xl border border-line bg-surface"
                  />
                ))}
              </div>
            )}
            {pickerOpen && cards && (
              <CardPicker
                cards={cards}
                apps={apps}
                tiles={tiles}
                meEmail={me?.email || ''}
                appsFailed={appsFailed}
                onAdd={id =>
                  saveCards([
                    ...cards,
                    { id, ...(id === 'activity' ? { size: 'lg' as const } : {}) },
                  ])
                }
                onClose={() => setPickerOpen(false)}
                onNewCard={() => {
                  void startNewCard()
                }}
                newCardBusy={newCardBusy}
                layout={
                  <HomeLayoutControls
                    isAdmin={isAdminRole(me?.role)}
                    customized={customized === true}
                    templateSet={orgTemplate?.set === true}
                    onResetMine={resetMyLayout}
                    onSaveOrg={saveOrgTemplate}
                    onResetOrg={resetOrgTemplate}
                  />
                }
              />
            )}
          </OpenTaskPanelCtx.Provider>
        </div>
      )}
      {taskPanel && (
        <TaskPanel
          taskNumber={taskPanel.task}
          title={taskPanel.title}
          onClose={() => setTaskPanel(null)}
        />
      )}
    </main>
  )
}

/** Recent activity — one wide bento panel with divided rows. Rows open their
 *  task INLINE in the slide-over panel (fallback: navigate) so catching up on
 *  a thread never leaves the dashboard. */
function RecentActivity({ home }: { home: HomeSummary }) {
  const navigate = useNavigate()
  const openTaskPanel = useContext(OpenTaskPanelCtx)
  return (
          <section className="h-full rounded-3xl border border-line/70 bg-surface/75 p-2 backdrop-blur-xl shadow-[0_1px_0_rgba(255,255,255,0.04)_inset,0_16px_40px_-20px_rgba(0,0,0,0.55)] sm:p-3">
            <h2 className={`flex items-center gap-1 pl-3 pb-1 pt-2 ${TILE_HEAD_PAD} text-2xs font-medium uppercase tracking-wide text-ink-muted`}>
              Recent tasks
              <TileAsk />
            </h2>
            {home.recent.length === 0 ? (
              <p className="px-3 pb-3 pt-1 text-[13px] text-ink-muted">
                No recent Neo tasks — start one and it shows up here.
              </p>
            ) : (
              <ul className="max-h-[24rem] divide-y divide-line overflow-y-auto overscroll-contain">
                {home.recent.map(row => {
                  const sty = sourceStyle(row.source)
                  const fresh = freshnessLabel(row)
                  const inner = (
                    <>
                      <span className="min-w-0 flex-1">
                        <span className="flex items-center gap-2 text-2xs uppercase tracking-wide text-ink-muted tnum">
                          {row.task_number != null && (
                            <span className="font-mono normal-case">#{row.task_number}</span>
                          )}
                          <span
                            className={clsx(
                              'rounded-pill px-1.5 py-0.5 font-medium normal-case tracking-normal',
                              sty.bg,
                              sty.color,
                            )}
                          >
                            {row.source}
                          </span>
                          {row.status && (
                            <>
                              <span aria-hidden="true">·</span>
                              <span>{row.status}</span>
                            </>
                          )}
                          {fresh && (
                            <>
                              <span aria-hidden="true">·</span>
                              <span>{fresh}</span>
                            </>
                          )}
                        </span>
                        <span className="mt-0.5 block truncate text-[15px] font-medium text-ink">
                          {row.title}
                        </span>
                      </span>
                      {row.task_number != null && (
                        <CaretRight
                          size={14}
                          weight="bold"
                          className="mt-1 shrink-0 text-ink-muted opacity-0 transition-opacity group-hover:opacity-100"
                        />
                      )}
                    </>
                  )

                  return (
                    <li key={row.id}>
                      {row.task_number != null ? (
                        <button
                          type="button"
                          onClick={() => {
                            if (openTaskPanel) openTaskPanel({ task: row.task_number!, title: row.title })
                            else navigate(`/tasks/${row.task_number}`)
                          }}
                          className="group flex w-full items-start gap-3 rounded-xl p-3 text-left transition-colors hover:bg-bubble/40 focus:outline-none focus-visible:bg-bubble/40"
                        >
                          {inner}
                        </button>
                      ) : (
                        <div className="flex items-start gap-3 p-3">{inner}</div>
                      )}
                    </li>
                  )
                })}
              </ul>
            )}
          </section>
  )
}
