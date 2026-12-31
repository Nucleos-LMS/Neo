import { useEffect, useRef, useState } from 'react'
import { menuAnchor, useKeepOnScreen, type MenuAnchor } from '../lib/visibleArea'
import { fmtUSD, useShowThreadCost } from '../lib/money'
import { createPortal } from 'react-dom'
import clsx from 'clsx'
import { Cpu, CaretDown, SteeringWheel, Headset, Star } from '@phosphor-icons/react'
import { Avatar } from './Avatar'
import { useHandsFree } from '../lib/handsFree'
import { StatusCycler } from './StatusCycler'
import { ModelRows } from './ModelMenu'
import type { Person } from '../lib/people'
import { taskIcon } from '../lib/taskIcon'
import { ToolsUsed, ToolsUsedChip } from './ToolsUsed'
import type {
  ToolChip, ModelOption, AutopilotPersona, AutopilotSettings,
} from '../lib/api'
import { getModels, getSettings } from '../lib/api'
import { PinDockButton } from './live/PinDock'
import { BrowserHeaderButton } from './live/BrowserHeaderButton'
import { WorkerHeaderButton } from './workers/WorkerPanel'
import { pillState, useBackgroundWork } from './workers/backgroundWork'
import { PhoenixButton } from './PhoenixButton'
import type { HeaderExpandProps } from '../lib/headerExpand'

export type LiveState = 'thinking' | 'online' | 'offline'

export function TaskHeader({
  taskNumber,
  title,
  status = 'pending',
  source = 'vulcan',
  participants = [],
  live = 'online',
  iconText,
  iconUrl,
  summary,
  tools,
  onEditSummary,
  onRenameTitle,
  model = '',
  onChangeModel,
  runtime = '',
  onChangeRuntime,
  selfDriving = false,
  selfDrivingMode = null,
  selfDrivingSuspended = false,
  autopilot,
  onToggleSelfDriving,
  onGenerateAutopilotPrompt,
  costUsd = 0,
  costTurns = 0,
  starred = false,
  onToggleStar,
  onPhoenixed,
  compact = false,
  expand,
  autoRun,
  onAutoRan,
}: HeaderExpandProps & {
  taskNumber: number
  title: string
  status?: 'pending' | 'done' | 'idle'
  source?: 'voice' | 'slack' | 'vulcan' | 'teams' | 'triage'
  participants?: Person[]
  /** Neo's real-time presence for this task — always visible in the sticky
   *  header so you can tell "processing vs idle vs unreachable" at any scroll. */
  live?: LiveState
  /** Extra context (the conversation) for picking the auto icon when the
   *  TITLE names nothing at all. Passed as its own part, never merged into
   *  the title: 40 message bodies outvoted the title and the icon wandered
   *  with the last thing discussed. */
  iconText?: string
  /** Real org-logo data URI (federated pipeline); when set, shown instead of
   *  the themed emoji so the thread matches its task-list card. */
  iconUrl?: string | null
  /** One-line AI summary (editable) + apps used, shown under the title. */
  summary?: string
  tools?: ToolChip[]
  onEditSummary?: () => void
  /** Rename the thread. Double-click (desktop) or long-press (mobile) the
   *  title to edit; saving calls this and locks the name against the auto-namer. */
  onRenameTitle?: (title: string) => void | Promise<void>
  /** Per-task model override id ("" = default). */
  model?: string
  /** Change the task's model; undefined hides the picker. */
  onChangeModel?: (id: string) => void | Promise<void>
  /** Per-thread runtime override ("" = Claude Code, the default;
   *  "neo" = opt-in to Neo's loop for this thread only). */
  runtime?: string
  /** Change the thread's runtime; undefined hides the testing section. */
  onChangeRuntime?: (rt: string) => void | Promise<void>
  /** Steering wheel state: while on, Neo parks its suggested next message
   *  from you as an approval card every few minutes. */
  selfDriving?: boolean
  /** "drafts" (tap to send) | "auto" (Full Autopilot — rainbow; eligible for
   *  auto-approve-commits, never sends a message on its own) | null off. */
  selfDrivingMode?: 'drafts' | 'auto' | null
  /** Armed but paused by the seat-billing gate (the seat hit its limit). */
  selfDrivingSuspended?: boolean
  /** This thread's autopilot settings — what the wheel's panel shows when it
   *  opens, so it confirms what is set rather than offering defaults it
   *  would then save over. */
  autopilot?: Partial<AutopilotSettings>
  /** Apply the panel: arm/disarm, mode, and any settings it changed.
   *  undefined hides the wheel. */
  onToggleSelfDriving?: (
    enabled: boolean,
    mode?: 'drafts' | 'auto',
    settings?: Partial<AutopilotSettings>,
  ) => void | Promise<void>
  /** Ask the server for a generated posture prompt for this thread. */
  onGenerateAutopilotPrompt?: (persona: AutopilotPersona) => Promise<string>
  /** Running spend for this thread in USD (every turn + every worker it has
   *  run). Hidden when zero — a thread that hasn't cost anything shouldn't
   *  carry a $0 chip. */
  costUsd?: number
  costTurns?: number
  /** Starred tasks pin to the top of the task list. */
  starred?: boolean
  /** Toggle the star; undefined hides the control. */
  onToggleStar?: () => void | Promise<void>
  /** Phoenix: called with the successor's task number after the button
   *  retires this thread (or when it already was). undefined hides it. */
  onPhoenixed?: (newTask: number) => void
  /** Bot-home threads: the bot band is the header. Keep only the status/cost
   *  line and the control cluster; drop icon, title and summary. */
  compact?: boolean
}) {
  const background = useBackgroundWork(taskNumber)
  const [iconFailed, setIconFailed] = useState(false)
  const [editingTitle, setEditingTitle] = useState(false)
  const [draftTitle, setDraftTitle] = useState(title)
  const pressTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  const beginEdit = () => {
    if (!onRenameTitle) return
    setDraftTitle(title)
    setEditingTitle(true)
  }
  const commitEdit = () => {
    const next = draftTitle.trim()
    setEditingTitle(false)
    if (next && next !== title) onRenameTitle?.(next)
  }
  // Spend is opt-in (Settings -> Threads). Off by default, so most people
  // never see a dollar figure in their thread header at all.
  const showCost = useShowThreadCost()
  const startPress = () => {
    if (!onRenameTitle) return
    pressTimer.current = setTimeout(beginEdit, 500)
  }
  const cancelPress = () => {
    if (pressTimer.current) clearTimeout(pressTimer.current)
    pressTimer.current = null
  }
  // Glass, like the composer (Avery: "the top bar area should
  // also have a glass background just like the bottom"). It used to be
  // solid + .edge-solid because WebKit's iOS 26 top-edge fade only stands
  // down for a solid full-width box at the top edge — but #ios-edge-cap
  // (index.html) now satisfies that test on every screen, so
  // the header no longer has to be the solid box itself. .edge-solid
  // would repaint it flat canvas on iOS, i.e. exactly the device the
  // glass is for, so it is gone here.
  return (
    // No static brand stripe on this header anymore — the animated rainbow
    // rule below the title is THE stripe on task pages (two stacked rainbow
    // lines read as clutter; the owner kept the animated one).
    <header data-task-header="" className={clsx('glass-slab-top border-b border-line px-4 sm:px-8', compact ? 'pb-1 pt-[calc(0.5rem_+_env(safe-area-inset-top))]' : 'pb-3 pt-[calc(0.75rem_+_env(safe-area-inset-top))]')}>
      <div data-hdr-row="" className="mx-auto flex max-w-[50rem] items-start gap-4">
        {compact ? null : iconUrl && !iconFailed ? (
          <span data-hdr-icon="" className="mt-0.5 flex h-10 w-10 shrink-0 items-center justify-center overflow-hidden rounded-card bg-paper ring-1 ring-line">
            <img src={iconUrl} alt="" className="h-7 w-7 object-contain" onError={() => setIconFailed(true)} />
          </span>
        ) : (
          <span data-hdr-icon="" className="mt-0.5 flex h-10 w-10 shrink-0 items-center justify-center rounded-card bg-bubble text-[22px] leading-none">
            {taskIcon(title, iconText)}
          </span>
        )}
        <div data-hdr-col="" className="flex-1 min-w-0">
          {/* ONE meta line, one status ("we don't need two
              statuses of both thinking and working … collapse those two into
              one status pill", "I shouldn't need to draft it two lines").
              The pill merges status + presence: StatusCycler icons (the fun
              ones he kept) + label, with presence as the small dot inside.
              The model picker rides the right end but — the round-2 lesson —
              stays SHRINKABLE (min-w-0 + truncate), so five nowrap children
              can never force the page wider than the screen again. */}
          {/* Just the identity/status strip now — the star/model/headset/
              wheel cluster that used to double this onto its own second row
              moved DOWN to share the tool-calls line (Avery: "put
              the thread stars and buttons on the tool calls line"). One line,
              never wraps. */}
          <div className="mb-1 flex min-w-0 items-center gap-2 text-2xs uppercase tracking-wide text-ink-muted tnum" data-hdr-meta="">
            <span className="shrink-0 font-mono">#{taskNumber}</span>
            <span aria-hidden="true" className="shrink-0">·</span>
            {/* 'vulcan' is the internal app name — show 'Web'. */}
            <span className="shrink-0">{source === 'vulcan' ? 'Web' : source}</span>
            <span aria-hidden="true" className="shrink-0">·</span>
            <StatusPill status={status} live={live} background={background} />
            {/* Spend so far on this thread. shrink-0 is safe: it's at most
                6 characters and it is the number the owner asked to see without
                leaving the thread. */}
            {showCost && fmtUSD(costUsd) && (
              <>
                <span aria-hidden="true" className="shrink-0">·</span>
                <span
                  className="shrink-0 tnum text-ink-mute"
                  title={`${fmtUSD(costUsd)} spent on this thread${
                    costTurns ? ` over ${costTurns} turns` : ''}`}
                >
                  {fmtUSD(costUsd)}
                </span>
              </>
            )}
          </div>
          {compact ? null : editingTitle ? (
            <input
              autoFocus
              value={draftTitle}
              onChange={e => setDraftTitle(e.target.value)}
              onBlur={commitEdit}
              onKeyDown={e => {
                if (e.key === 'Enter') { e.preventDefault(); commitEdit() }
                else if (e.key === 'Escape') { e.preventDefault(); setEditingTitle(false) }
              }}
              maxLength={120}
              aria-label="Rename thread"
              className="w-full rounded-sm border border-sage bg-paper px-1.5 py-0.5 font-serif text-xl font-medium leading-tight text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sage"
            />
          ) : (
            <h1
              data-hdr-title=""
              className={clsx(
                // Wraps, never truncates ("no reason to
                // truncate the title and subtitle").
                'break-words font-serif text-xl font-medium leading-tight text-ink',
                onRenameTitle && 'cursor-text select-none',
              )}
              title={onRenameTitle ? 'Double-click or long-press to rename' : undefined}
              onDoubleClick={beginEdit}
              onPointerDown={startPress}
              onPointerUp={cancelPress}
              onPointerLeave={cancelPress}
            >
              {title}
            </h1>
          )}
          {!compact && (summary || onEditSummary) && (
            <button
              type="button"
              onClick={onEditSummary}
              title="Edit summary"
              data-hdr-summary=""
              className="mt-0.5 block max-w-full break-words text-left text-[13px] text-ink-soft hover:text-ink"
            >
              {summary || <span className="italic text-ink-muted">Add a summary…</span>}
            </button>
          )}
          {/* Tool-calls line doubles as the control cluster's home now: the
              star/pin/model/headset/wheel row used to sit directly under the
              status pill as its own line, pushing the title down — moved
              here so the header is "#task · status · cost" / title / summary
              / "N tools [icons] ……… controls", not two separate rows of
              buttons. Renders even with zero tools so the controls always
              have a line to live on. */}
          {(onToggleStar || onChangeModel || onToggleSelfDriving || onPhoenixed || (tools && tools.length > 0)) && (
            <div data-hdr-controls="" className="mt-1 flex min-w-0 items-center justify-between gap-1 sm:gap-2">
              {/* Star leads the tools line (Avery: "star to the
                  left of the tools in the same line"). */}
              {/* Phone: the strip CLIPS (overflow-hidden) instead of
                  painting its tool chips under the control cluster, which
                  at 390px with the always-on Browser globe + Phoenix it did.
                  -ml-2/pl-2 keep the star's
                  -ml-2 hit box inside the clip; sm+ has room and keeps the
                  chips' hover tooltips unclipped. flex-1 on phone gives
                  ToolsUsed a stable width to measure, so it shows whole
                  logos + a "+N" chip instead of a cut "2 too".
                  Attempt 2: on phone that width was exactly the
                  star, so the strip was clipped to nothing. Phone now holds
                  only the star here (flex-none) and shows <ToolsUsedChip> as
                  its own row item below; sm+ is unchanged. */}
              <span data-hdr-tools="" className="-ml-2 flex min-w-0 flex-none items-center gap-1 overflow-hidden pl-2 sm:ml-0 sm:flex-none sm:overflow-visible sm:pl-0">
                {onToggleStar && (
                  <button
                    type="button"
                    onClick={() => onToggleStar()}
                    aria-label={starred ? 'Unstar thread' : 'Star thread'}
                    aria-pressed={starred}
                    className={clsx(
                      '-ml-2 flex h-9 w-9 shrink-0 items-center justify-center rounded-pill transition-colors sm:-ml-1 sm:h-6 sm:w-6',
                      starred ? 'text-orange' : 'text-ink-muted hover:text-orange',
                    )}
                  >
                    <Star size={15} weight={starred ? 'fill' : 'regular'} />
                  </button>
                )}
                {tools && tools.length > 0 && <ToolsUsed tools={tools} fitWhole className="hidden sm:inline-flex" />}
              </span>
              {/* Phone-only tools indicator, its own shrink-0 item: never
                  clipped, never over the star. mx-auto parks it in the free
                  space so it keeps clear air from the star AND the Phoenix
                  button (neither reads it as their count). */}
              {tools && tools.length > 0 && <ToolsUsedChip tools={tools} className="mx-auto sm:hidden" />}
              {/* NO shrink-0 on the row above this is fine since it already
                  hides when empty; this cluster keeps shrink-0 so it never
                  gives width back to a tools strip that can scroll/truncate
                  on its own instead (overflow lesson still
                  applies, just to a new neighbor). */}
              <span className="ml-auto flex shrink-0 items-center gap-0 sm:gap-1.5">
                {onPhoenixed && <PhoenixButton taskNumber={taskNumber} onPhoenixed={onPhoenixed} />}
                {/* In the task sheet these three EXPAND to the full page and
                    run there (lib/headerExpand: what they open paints
                    under the sheet). Everything after them works inline. */}
                <BrowserHeaderButton taskNumber={taskNumber} expand={expand} autoRun={autoRun} onAutoRan={onAutoRan} />
                <WorkerHeaderButton taskNumber={taskNumber} expand={expand} autoRun={autoRun} onAutoRan={onAutoRan} />
                <PinDockButton taskNumber={taskNumber} expand={expand} autoRun={autoRun} onAutoRan={onAutoRan} />
                {onChangeModel && (
                  <ModelPicker
                    model={model}
                    onChange={onChangeModel}
                    runtime={runtime}
                    onChangeRuntime={onChangeRuntime}
                  />
                )}
                <HandsFreeToggle />
                {onToggleSelfDriving && (
                  <AutopilotControl
                    on={selfDriving}
                    mode={selfDrivingMode}
                    suspended={selfDrivingSuspended}
                    settings={autopilot}
                    onApply={onToggleSelfDriving}
                    onGeneratePrompt={onGenerateAutopilotPrompt}
                  />
                )}
              </span>
            </div>
          )}
        </div>
        {participants.length > 0 && (
          <div
            data-hdr-people=""
            className="flex shrink-0 -space-x-2"
            aria-label={`${participants.length} participants`}
          >
            {participants.slice(0, 4).map(p => (
              <Avatar
                key={p.id}
                person={p}
                size="sm"
                className="ring-2 ring-canvas"
              />
            ))}
            {participants.length > 4 && (
              <span className="inline-flex h-7 w-7 items-center justify-center rounded-pill bg-line text-[11px] font-medium text-ink-soft ring-2 ring-canvas">
                +{participants.length - 4}
              </span>
            )}
          </div>
        )}
      </div>
    </header>
  )
}

function StatusPill({ status, live = 'online', background = 0 }: {
  status: 'pending' | 'done' | 'idle'
  live?: LiveState
  /** Live detach jobs / pane runs: the turn may be done, the work isn't. */
  background?: number
}) {
  const styles = {
    pending: 'bg-sand-soft text-ink',
    background: 'bg-sand-soft text-ink',
    done: 'bg-sage-soft text-sage-deep',
    idle: 'bg-line text-ink-muted',
  }
  const pill = pillState(status, background)
  const label = pill.label
  // Presence lives INSIDE the status pill as the small dot — one pill,
  // not a second "Thinking" label saying the same thing as "working".
  const dot = { thinking: 'bg-echo', online: 'bg-green', offline: 'bg-ink-muted' }[live]
  return (
    <span
      className={clsx(
        // min-w-0 + a truncating label, NOT shrink-0: on the narrowest
        // screens the status word gives way after the model name does, so
        // the mode toggles at the row's right end never get pushed off the
        // page (the headset toggle did exactly that).
        'inline-flex min-w-0 items-center gap-1 rounded-pill px-2 py-1 text-[11px] font-medium normal-case tracking-normal',
        styles[pill.key],
      )}
      data-status-pill={pill.key}
      aria-label={`${label} — Neo is ${live}`}
    >
      <StatusCycler status={pill.key === 'background' ? 'pending' : status} size={12} />
      <span className="truncate">{label}</span>
      <span className="relative ml-0.5 flex h-1.5 w-1.5" aria-hidden="true">
        {live === 'thinking' && (
          <span className={clsx('absolute inline-flex h-full w-full animate-ping rounded-full opacity-70', dot)} />
        )}
        <span className={clsx('relative inline-flex h-1.5 w-1.5 rounded-full', dot)} />
      </span>
    </span>
  )
}

function ModelPicker({ model, onChange, runtime = '', onChangeRuntime }: {
  model: string
  onChange: (id: string) => void | Promise<void>
  /** Per-thread runtime override ("" = Claude Code; "neo" = Neo's loop). */
  runtime?: string
  onChangeRuntime?: (rt: string) => void | Promise<void>
}) {
  const [open, setOpen] = useState(false)
  const [opts, setOpts] = useState<ModelOption[]>([])
  const [labels, setLabels] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const [rect, setRect] = useState<MenuAnchor | null>(null)
  const btnRef = useRef<HTMLButtonElement>(null)
  // The menu is portalled to <body>, so it is NOT inside btnRef. Without its
  // own ref the outside-click handler below treated a tap ON A MENU ROW as
  // "outside", closed the menu, and unmounted it before the click could
  // dispatch — so picking a model silently did nothing (
  // "only the dropdown hasn't been working"). ContactPillInput never hit this
  // because its menu renders inside the ref it tests.
  const menuRef = useRef<HTMLDivElement>(null)
  useKeepOnScreen(menuRef, open)
  useEffect(() => {
    getModels().then(r => { setOpts(r.models); setLabels(r.labels ?? {}) }).catch(() => {})
  }, [])
  const place = () => {
    if (btnRef.current) setRect(menuAnchor(btnRef.current))
  }
  useEffect(() => {
    if (!open) return
    place()
    const onDoc = (e: MouseEvent) => {
      const t = e.target as Node
      if (btnRef.current?.contains(t) || menuRef.current?.contains(t)) return
      setOpen(false)
    }
    // Any scroll inside the app closes it (position would otherwise drift),
    // except the menu's own: "More models" makes it taller than a phone.
    const onScroll = (e: Event) => {
      if (e.target instanceof Node && menuRef.current?.contains(e.target)) return
      setOpen(false)
    }
    document.addEventListener('mousedown', onDoc)
    window.addEventListener('resize', onScroll)
    window.addEventListener('scroll', onScroll, true)
    return () => {
      document.removeEventListener('mousedown', onDoc)
      window.removeEventListener('resize', onScroll)
      window.removeEventListener('scroll', onScroll, true)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open])
  const current = opts.find(o => o.id === (model || ''))
  // A pin the org's allowlist no longer offers still shows its own name.
  const label = current?.label ?? labels[model] ?? opts[0]?.label ?? 'Default'  // server labels the "" row from resolve_model()
  const pick = async (id: string) => {
    setOpen(false)
    if (id === (model || '')) return
    setBusy(true)
    try { await onChange(id) } finally { setBusy(false) }
  }
  const pickRuntime = async (rt: string) => {
    setOpen(false)
    if (!onChangeRuntime || rt === (runtime || '')) return
    setBusy(true)
    try { await onChangeRuntime(rt) } finally { setBusy(false) }
  }
  return (
    <>
      <button
        ref={btnRef}
        type="button"
        onClick={() => setOpen(o => !o)}
        disabled={busy}
        aria-label={`Model: ${label} (tap to change)`}
        className={clsx(
          // min-w-0 + a truncating label: on a narrow phone the MODEL NAME
          // gives way, never the page (the round-2 overflow lesson).
          'inline-flex h-9 min-w-0 items-center gap-1 rounded-pill bg-bubble/70 px-2.5 text-[11px] font-medium normal-case tracking-normal text-ink-soft hover:text-ink disabled:opacity-60 sm:h-auto sm:px-2 sm:py-1',
        )}
      >
        <Cpu size={12} weight="bold" className="shrink-0 opacity-70" />
        {/* On phone widths the name hides outright instead of truncating:
            "wo…"+"F.." side by side read as a rendering bug, an icon-only
            picker reads as a control. The pill keeps its whole word. */}
        <span className="truncate max-[430px]:hidden">{label}</span>
        <CaretDown size={10} weight="bold" className="shrink-0 opacity-60" />
      </button>
      {open && rect && opts.length > 0 && createPortal(
        <div
          ref={menuRef}
          role="menu"
          aria-label="Model"
          // Portal to <body>: escapes the glass header's backdrop-filter
          // stacking context, which otherwise traps + hides the menu.
          className="fixed z-[100] w-52 overflow-y-auto overscroll-contain rounded-card border border-line bg-paper shadow-lift"
          style={rect}
        >
          <ModelRows options={opts} value={model || ''} onPick={pick} />
          {/* Per-thread runtime. Claude Code is the default on
              every thread (owner rollback); Neo's loop is the
              opt-in for this one thread. Cutover-era "claude_code" rows
              mean the same as the default, so they light the default row. */}
          {onChangeRuntime && (
            <>
              <div className="border-t border-line px-3 pb-0.5 pt-1.5 text-[10px] font-semibold uppercase tracking-wide text-ink-muted">
                Runtime · testing
              </div>
              {[
                { id: '', label: 'Claude Code', sub: 'Default' },
                { id: 'neo', label: 'Neo loop', sub: 'Experimental, this thread only' },
              ].map(r => {
                const cur = runtime === 'claude_code' ? '' : (runtime || '')
                const active = r.id === cur
                return (
                  <button
                    key={r.id || 'neo'}
                    type="button"
                    onClick={() => pickRuntime(r.id)}
                    className={clsx(
                      'flex w-full items-start gap-2 px-3 py-2 text-left hover:bg-bubble',
                      active && 'bg-bubble/60',
                    )}
                  >
                    <span className={clsx('mt-1 h-1.5 w-1.5 shrink-0 rounded-full', active ? 'bg-echo' : 'bg-transparent')} />
                    <span className="min-w-0">
                      <span className="flex items-center gap-1.5">
                        <span className="truncate text-[13px] font-medium text-ink">{r.label}</span>
                        {r.id === 'neo' && (
                          <span className="shrink-0 rounded-pill bg-amber/15 px-1.5 py-0.5 text-[9px] font-semibold uppercase tracking-wide text-amber-deep">
                            Experimental
                          </span>
                        )}
                      </span>
                      <span className="block text-[11px] text-ink-muted">{r.sub}</span>
                    </span>
                  </button>
                )
              })}
            </>
          )}
        </div>,
        document.body,
      )}
    </>
  )
}



/**
 * The headset (a way to START hands-free listening without
 * first playing a message back). It sits beside the steering wheel because
 * they are the same kind of thing — a mode you arm on the thread — and reads
 * the session straight from context: tapping it opens the mic and you just
 * talk (say "send" to send); nothing already in the thread is read aloud.
 * It also shows ON when a session was armed from a message's play button, so
 * one glance at the header answers "is this thread live on audio?", and one
 * tap here always ends the session wherever it started. Sage, not blue — the
 * hands-free strip's color, so the two modes never read as one.
 */
function HandsFreeToggle() {
  const hf = useHandsFree()
  if (!hf) return null
  const on = hf.active
  return (
    <button
      type="button"
      aria-pressed={on}
      aria-label="Hands-free"
      title={on
        ? 'Hands-free is on — tap to stop listening'
        : 'Hands-free: talk to this thread, say "send" to send'}
      onClick={() => (on ? hf.stop() : hf.startListening())}
      className={clsx(
        'flex h-9 w-9 shrink-0 items-center justify-center rounded-pill transition-colors sm:h-6 sm:w-6',
        'focus:outline-none focus-visible:ring-2 focus-visible:ring-sage',
        on
          ? 'bg-sage text-paper'
          : 'text-ink-muted hover:bg-bubble hover:text-ink',
      )}
    >
      <Headset size={14} weight={on ? 'fill' : 'regular'} />
    </button>
  )
}

/** The posture presets, mirrored from SELF_DRIVE_PERSONAS in
 *  neo/web/routes/tasks.py. Only the labels live here — the prompt text that
 *  actually runs is generated server-side, so there is one copy of the words
 *  that matter. */
const PERSONAS: { slug: AutopilotPersona; label: string; blurb: string }[] = [
  { slug: 'steady', label: 'Steady', blurb: 'Balanced — the default voice' },
  { slug: 'assertive', label: 'Assertive', blurb: 'Decisive — makes the call' },
  { slug: 'cautious', label: 'Cautious', blurb: 'Careful — defers anything ambiguous' },
  { slug: 'bold', label: 'Bold', blurb: 'Ambitious — takes the bigger swing' },
  { slug: 'terse', label: 'Terse', blurb: 'One line, instruction only' },
  { slug: 'custom', label: 'Custom', blurb: 'Write the posture yourself' },
]

/** The global ceiling the server falls back to when a thread has none. */
const DEFAULT_MAX_STREAK = 8

type Draft = {
  mode: 'drafts' | 'auto'
  minutes: number
  max_streak: number
  on_seat: boolean
  resume: boolean
  persona: AutopilotPersona
  prompt: string
  prompt_edited: boolean
  auto_commit: boolean
}

function draftFrom(
  mode: 'drafts' | 'auto' | null,
  s: Partial<AutopilotSettings> | undefined,
): Draft {
  return {
    mode: mode === 'auto' ? 'auto' : 'drafts',
    minutes: Number(s?.minutes) > 0 ? Number(s?.minutes) : 2,
    max_streak: Number(s?.max_streak) > 0 ? Number(s?.max_streak) : DEFAULT_MAX_STREAK,
    on_seat: Boolean(s?.on_seat),
    resume: s?.resume === undefined ? true : Boolean(s.resume),
    persona: (s?.persona as AutopilotPersona) || 'steady',
    prompt: s?.prompt ?? '',
    prompt_edited: Boolean(s?.prompt_edited),
    auto_commit: Boolean(s?.auto_commit),
  }
}

/**
 * The steering wheel arms self-driving. OFF is the quiet outline; ON is the
 * filled wheel on blue.
 *
 * It stopped being a bare toggle: pressing it opens the
 * thread's autopilot PANEL — cadence, how many messages before it pauses for
 * you, posture, and the seat-billing rules — and pressing it again REOPENS that
 * panel rather than switching autopilot off ("you put in or confirm settings
 * and access it again by pressing full autopilot again"). Disarming is its
 * own control at the foot of the panel, because a press that sometimes
 * configures and sometimes stops is a press nobody can predict.
 *
 * Settings are per THREAD, not per account: two armed threads are usually
 * armed for different work, so one global cadence or posture would be wrong
 * in at least one of them.
 */
function AutopilotControl({
  on,
  mode = null,
  suspended = false,
  settings,
  onApply,
  onGeneratePrompt,
}: {
  on: boolean
  mode?: 'drafts' | 'auto' | null
  /** Armed but paused by the seat-billing gate — shown, not hidden. */
  suspended?: boolean
  settings?: Partial<AutopilotSettings>
  onApply: (
    enabled: boolean,
    mode?: 'drafts' | 'auto',
    settings?: Partial<AutopilotSettings>,
  ) => void | Promise<void>
  onGeneratePrompt?: (persona: AutopilotPersona) => Promise<string>
}) {
  const [busy, setBusy] = useState(false)
  const [optimistic, setOptimistic] = useState<{ on: boolean; mode: 'drafts' | 'auto' | null } | null>(null)
  const [menuOpen, setMenuOpen] = useState(false)
  const [panelOpen, setPanelOpen] = useState(false)
  // Position AND max height, re-measured together (open, scroll, resize): a
  // cap that lags the anchor puts the panel's Save button below the fold.
  const [rect, setRect] = useState<MenuAnchor | null>(null)
  // Server-refused arm (hands-free gated off, no paired device): the
  // optimistic state silently snapping back reads as a dead button, so show
  // the server's own explanation for a few seconds instead.
  const [notice, setNotice] = useState<string | null>(null)
  const [draft, setDraft] = useState<Draft>(() => draftFrom(mode, settings))
  // WHICH METER IS PAYING. 'none' (no seat billing this person's turns at
  // all) is a different thing from 'parked' (a seat that is merely out of
  // allowance until its cooldown ends): the first can never open the gate,
  // the second opens by itself in a few hours. 'unknown' (lookup failed)
  // deliberately behaves like 'ready' — the server is the real gate, and a
  // flaky status call must not make a legitimate setting unreachable.
  const [seat, setSeat] = useState<'loading' | 'none' | 'ready' | 'parked' | 'unknown'>('loading')
  const [seatResetsAt, setSeatResetsAt] = useState(0)
  const [generating, setGenerating] = useState(false)
  // A persona switch that would throw away words the person typed asks first.
  const [pendingPersona, setPendingPersona] = useState<AutopilotPersona | null>(null)
  useEffect(() => {
    if (!notice) return
    const t = setTimeout(() => setNotice(null), 8000)
    return () => clearTimeout(t)
  }, [notice])
  const btnRef = useRef<HTMLButtonElement>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  useKeepOnScreen(menuRef, menuOpen)
  const panelRef = useRef<HTMLDivElement>(null)
  // Long-press opens the quick mode menu ("hold it down for
  // a long press, then the dropdown will show up"); the flag stops the
  // pointerup from ALSO firing the click.
  const holdTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const heldRef = useRef(false)
  const shownOn = optimistic ? optimistic.on : on
  const shownMode = optimistic ? optimistic.mode : (on ? (mode ?? 'drafts') : null)
  const auto = shownOn && shownMode === 'auto'
  // Drop the optimistic value once the server's answer agrees with it.
  useEffect(() => {
    if (optimistic && optimistic.on === on
        && (!optimistic.on || optimistic.mode === (mode ?? 'drafts'))) {
      setOptimistic(null)
    }
  }, [on, mode, optimistic])
  // The keyboard usually arrives AFTER the tap that focused a field in the
  // panel (the real phone order). The panel then shrinks to the area above the
  // keyboard but its own scroll position stays put, so the focused field can be
  // left below the fold, hidden behind the keyboard. Bring it back into view
  // when the panel's room changes (found by e2e/realOrder.spec.ts at 320x568).
  useEffect(() => {
    const p = panelRef.current
    const a = document.activeElement as HTMLElement | null
    if (!panelOpen || !p || !a || !p.contains(a)) return
    a.scrollIntoView({ block: 'nearest' })
  }, [panelOpen, rect?.top, rect?.maxHeight])
  const anchor = () => {
    if (!btnRef.current) return
    const next = menuAnchor(btnRef.current)
    // Scroll now re-anchors instead of dismissing, so this runs on every
    // scroll event. The header is sticky and the button almost never moves,
    // so bail unless it (or the available room) actually changed — a fresh
    // object every frame would re-render the open panel ~60x/sec and fight
    // with typing in it.
    setRect(r => (r && r.top === next.top && r.right === next.right
                  && r.maxHeight === next.maxHeight ? r : next))
  }
  // Dismissal + repositioning for whichever surface is open.
  useEffect(() => {
    if (!menuOpen && !panelOpen) return
    anchor()
    const onDoc = (e: MouseEvent) => {
      const t = e.target as Node
      if (btnRef.current?.contains(t) || menuRef.current?.contains(t)
          || panelRef.current?.contains(t)) return
      setMenuOpen(false)
      setPanelOpen(false)
    }
    const onEsc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { setMenuOpen(false); setPanelOpen(false) }
    }
    // The panel is a tall scrolling FORM, so it FOLLOWS the page instead of
    // closing on scroll the way the short model menu above does (the owner:
    // "if you try to scroll on it or even select any items in it
    // closes"). Two different scrolls reach a capture-phase listener and
    // BOTH were dismissing it:
    //   1. scrolling the panel's OWN overflow — the gesture is inside the
    //      surface, so it was never a dismissal;
    //   2. the scroll the BROWSER performs to bring a focused field into
    //      view, which is why merely tapping a control near the bottom shut
    //      the panel the moment it was touched.
    // Anything outside the surface just re-anchors: the header is sticky, so
    // the button has not actually moved and there is nothing to dismiss.
    const onScroll = (e: Event) => {
      const t = e.target as Node | null
      if (t && (menuRef.current?.contains(t) || panelRef.current?.contains(t))) return
      anchor()
    }
    const onResize = () => anchor()
    const vv = window.visualViewport
    vv?.addEventListener('resize', onResize)
    vv?.addEventListener('scroll', onResize)
    document.addEventListener('mousedown', onDoc)
    document.addEventListener('keydown', onEsc)
    window.addEventListener('resize', onResize)
    window.addEventListener('scroll', onScroll, true)
    return () => {
      document.removeEventListener('mousedown', onDoc)
      document.removeEventListener('keydown', onEsc)
      window.removeEventListener('resize', onResize)
      window.removeEventListener('scroll', onScroll, true)
      vv?.removeEventListener('resize', onResize)
      vv?.removeEventListener('scroll', onResize)
    }
  }, [menuOpen, panelOpen])
  // Billing state, read when the panel opens. A seat that is CONNECTED but
  // not switched on for this person's turns ("use my seat first") still
  // bills the org key on every turn, so it is 'none' here — the gate would
  // be guarding spend that is already going to the key regardless. Same
  // three-way split as spawn_options.seat_gate_state, which is the server
  // side of this exact decision.
  useEffect(() => {
    if (!panelOpen) return
    let live = true
    setSeat('loading')
    getSettings()
      .then(r => {
        if (!live) return
        const billing = Boolean(r.seat?.connected) && Boolean(r.settings?.seat_first)
        setSeatResetsAt(Number(r.seat?.exhausted_until) || 0)
        setSeat(!billing ? 'none' : r.seat?.exhausted ? 'parked' : 'ready')
      })
      .catch(() => { if (live) { setSeat('unknown'); setSeatResetsAt(0) } })
    return () => { live = false }
  }, [panelOpen])

  const openPanel = (m?: 'drafts' | 'auto') => {
    setDraft(draftFrom(m ?? (on ? mode : null) ?? 'drafts', settings))
    setPendingPersona(null)
    setNotice(null)
    setMenuOpen(false)
    anchor()
    setPanelOpen(true)
  }
  const apply = async (enabled: boolean, m?: 'drafts' | 'auto',
                       s?: Partial<AutopilotSettings>) => {
    setMenuOpen(false)
    setNotice(null)
    setOptimistic({ on: enabled, mode: enabled ? (m ?? 'drafts') : null })
    setBusy(true)
    try {
      await onApply(enabled, m, s)
      setPanelOpen(false)
    } catch (e) {
      setOptimistic(null)  // the server said no; fall back to the truth
      anchor()
      setNotice(e instanceof Error && e.message
        ? e.message
        : 'Autopilot could not be changed.')
    } finally {
      setBusy(false)
    }
  }
  const pickPersona = async (slug: AutopilotPersona) => {
    // Their words are not collateral damage of a preset change.
    if (draft.prompt_edited && draft.prompt.trim() && slug !== draft.persona) {
      setPendingPersona(slug)
      return
    }
    await loadPersona(slug)
  }
  const loadPersona = async (slug: AutopilotPersona) => {
    setPendingPersona(null)
    setDraft(d => ({ ...d, persona: slug, prompt_edited: false }))
    // "Custom" is theirs to write — there is nothing to generate.
    if (slug === 'custom') return
    if (!onGeneratePrompt) return
    setGenerating(true)
    try {
      const text = await onGeneratePrompt(slug)
      setDraft(d => (d.persona === slug ? { ...d, prompt: text } : d))
    } catch {
      // The seed is the fallback server-side; leaving the box as-is is the
      // honest client-side equivalent — never blank what they can still edit.
    } finally {
      setGenerating(false)
    }
  }
  const armHold = () => {
    heldRef.current = false
    if (holdTimer.current) clearTimeout(holdTimer.current)
    holdTimer.current = setTimeout(() => {
      heldRef.current = true
      // A thumb press wider than the 24px button can still start iOS text
      // selection on the neighbouring header text; drop it so the Copy/Look
      // Up callout never fights the menu.
      window.getSelection()?.removeAllRanges()
      setPanelOpen(false)
      anchor()
      setMenuOpen(true)
    }, 450)
  }
  const cancelHold = () => {
    if (holdTimer.current) { clearTimeout(holdTimer.current); holdTimer.current = null }
  }
  const seatDisabled = seat === 'loading' || seat === 'none'
  const seatFrees = seatResetsAt
    ? new Date(seatResetsAt * 1000).toLocaleTimeString(undefined,
        { hour: 'numeric', minute: '2-digit' })
    : ''
  const seatHint = seat === 'loading'
    ? 'Checking which meter is paying…'
    : seat === 'none'
      ? 'Connect your Claude seat in Settings to use this'
      : seat === 'parked'
        ? `Your seat is at its limit${seatFrees ? ` until about ${seatFrees}` : ''} — autopilot would wait`
        : seat === 'ready'
          ? 'Your seat is paying for your turns right now'
          : 'Runs only while your Claude seat pays, never the API key'
  return (
    <>
      <button
        ref={btnRef}
        type="button"
        aria-pressed={shownOn}
        aria-haspopup="dialog"
        aria-expanded={panelOpen}
        title={suspended
          ? 'Autopilot is paused — your Claude seat hit its limit. Tap for settings.'
          : auto
            ? 'Full Autopilot — message suggestions still wait for your tap; can auto-approve its own code changes. Tap for settings; hold for modes.'
            : shownOn
              ? 'Autopilot is on — Neo drafts your next message. Tap for settings; hold for modes.'
              : 'Autopilot: let Neo draft your next message. Tap to set it up.'}
        aria-label="Autopilot"
        disabled={busy}
        onPointerDown={armHold}
        onPointerUp={cancelHold}
        onPointerLeave={cancelHold}
        onPointerCancel={cancelHold}
        onContextMenu={e => { e.preventDefault(); anchor(); setMenuOpen(true) }}
        onClick={() => {
          if (heldRef.current) { heldRef.current = false; return }
          // The press OPENS SETTINGS. It never disarms — that lives in the
          // panel, so a press can't mean two opposite things.
          if (panelOpen) setPanelOpen(false)
          else openPanel()
        }}
        className={clsx(
          'flex h-9 w-9 shrink-0 items-center justify-center rounded-pill transition-colors sm:h-6 sm:w-6',
          'focus:outline-none focus-visible:ring-2 focus-visible:ring-blue disabled:opacity-60',
          suspended
            ? 'bg-bubble text-ink-muted ring-1 ring-inset ring-line'
            : auto
              ? 'rainbow-wheel text-white'
              : shownOn
                ? 'bg-blue text-on-blue'
                : 'text-ink-muted hover:bg-bubble hover:text-ink',
        )}
      >
        <SteeringWheel size={14} weight={shownOn && !suspended ? 'fill' : 'regular'} />
      </button>
      {menuOpen && rect && createPortal(
        <div
          ref={menuRef}
          role="menu"
          // Portal to <body>: escapes the glass header's backdrop-filter
          // stacking context, same as the model picker above.
          className="fixed z-[100] w-64 overflow-y-auto overscroll-contain rounded-card border border-line bg-paper shadow-lift"
          style={rect}
        >
          <button
            type="button"
            role="menuitem"
            onClick={() => openPanel('drafts')}
            className={clsx('flex w-full items-start gap-2 px-3 py-2 text-left hover:bg-bubble',
              shownOn && !auto && 'bg-bubble/60')}
          >
            <SteeringWheel size={16} weight="fill" className="mt-0.5 shrink-0 text-blue" />
            <span className="min-w-0">
              <span className="block text-[13px] font-medium text-ink">Autopilot</span>
              <span className="block text-[11px] text-ink-muted">Neo drafts your next message — you tap to send</span>
            </span>
          </button>
          <button
            type="button"
            role="menuitem"
            onClick={() => openPanel('auto')}
            className={clsx('flex w-full items-start gap-2 px-3 py-2 text-left hover:bg-bubble',
              auto && 'bg-bubble/60')}
          >
            <span className="rainbow-wheel mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded-full">
              <SteeringWheel size={12} weight="fill" className="text-white" />
            </span>
            <span className="min-w-0">
              <span className="block text-[13px] font-medium text-ink">Full Autopilot</span>
              <span className="block text-[11px] text-ink-muted">Message suggestions still wait for your tap — can also auto-approve its own code changes</span>
            </span>
          </button>
          {shownOn && (
            <button
              type="button"
              role="menuitem"
              onClick={() => apply(false)}
              className="flex w-full items-start gap-2 border-t border-line px-3 py-2 text-left hover:bg-bubble"
            >
              <SteeringWheel size={16} weight="regular" className="mt-0.5 shrink-0 text-ink-muted" />
              <span className="block text-[13px] font-medium text-ink">Turn off</span>
            </button>
          )}
        </div>,
        document.body,
      )}
      {panelOpen && rect && createPortal(
        <div
          ref={panelRef}
          role="dialog"
          aria-label="Autopilot settings"
          className="fixed z-[100] w-[20rem] max-w-[calc(100vw-1rem)] overflow-y-auto overscroll-contain rounded-card border border-line bg-paper shadow-lift"
          style={{ top: rect.top, right: Math.max(rect.right, 8),
                   // Secondary cap for very tall screens — rect.maxHeight is
                   // already the real room under the button. 34rem was
                   // shorter than the panel's own content, so it truncated
                   // the panel even when the anchor had plenty of room.
                   maxHeight: Math.min(rect.maxHeight, 46 * 16) }}
        >
          <div className="space-y-3 p-3">
            {suspended && (
              <p className="rounded-card bg-bubble px-2 py-1.5 text-[11px] text-ink-muted">
                Paused — your Claude seat is at its limit.
                {draft.resume ? ' It starts again by itself when the seat is free.' : ''}
              </p>
            )}
            {/* Mode. Both tiers live in one panel because this is the
                autopilot's settings, not Full Autopilot's (
                "this would be the regular autopilot settings"). */}
            <div className="flex rounded-pill bg-bubble p-0.5">
              {(['drafts', 'auto'] as const).map(m => (
                <button
                  key={m}
                  type="button"
                  onClick={() => setDraft(d => ({ ...d, mode: m }))}
                  className={clsx(
                    'flex-1 rounded-pill px-2 py-1 text-[12px] font-medium transition-colors',
                    draft.mode === m ? 'bg-paper text-ink shadow-sm' : 'text-ink-muted',
                  )}
                >
                  {m === 'drafts' ? 'Autopilot' : 'Full Autopilot'}
                </button>
              ))}
            </div>
            <p className="text-[11px] text-ink-muted">
              {draft.mode === 'auto'
                ? 'Neo still drafts your next message and parks it as a card — nothing sends without you. Full Autopilot can additionally auto-approve its own code changes below.'
                : 'Neo drafts your next message and parks it as a card. Nothing sends without you.'}
            </p>

            <label className="block">
              <span className="block text-[12px] font-medium text-ink">Check every</span>
              <span className="mt-1 flex items-center gap-2">
                <input
                  type="number"
                  min={1}
                  max={1440}
                  value={draft.minutes}
                  onChange={e => setDraft(d => ({ ...d, minutes: Number(e.target.value) }))}
                  className="w-20 rounded-card border border-line bg-paper px-2 py-1 text-[13px] text-ink"
                />
                <span className="text-[12px] text-ink-muted">minutes</span>
              </span>
            </label>

            <label className={clsx('block', draft.mode !== 'auto' && 'opacity-50')}>
              <span className="block text-[12px] font-medium text-ink">Pause for me after</span>
              <span className="mt-1 flex items-center gap-2">
                <input
                  type="number"
                  min={1}
                  max={50}
                  disabled={draft.mode !== 'auto'}
                  value={draft.max_streak}
                  onChange={e => setDraft(d => ({ ...d, max_streak: Number(e.target.value) }))}
                  className="w-20 rounded-card border border-line bg-paper px-2 py-1 text-[13px] text-ink disabled:bg-bubble"
                />
                <span className="text-[12px] text-ink-muted">messages in a row</span>
              </span>
              {draft.mode !== 'auto' && (
                <span className="mt-1 block text-[11px] text-ink-muted">
                  Only applies to Full Autopilot — every draft already waits for you.
                </span>
              )}
            </label>

            {/* Auto-approve commits: the one thing Full
                Autopilot can do without a tap — approve THIS thread's own
                selfmod cards. Off by default, Full-Autopilot-only, and the
                server refuses turning it on for anyone but a super admin. */}
            <div className={clsx('flex items-start justify-between gap-2',
              draft.mode !== 'auto' && 'opacity-50')}>
              <span className="min-w-0">
                <span className="block text-[12px] font-medium text-ink">Auto-approve commits</span>
                <span className="block text-[11px] text-ink-muted">
                  {draft.mode !== 'auto'
                    ? 'Only applies to Full Autopilot.'
                    : 'Ships this thread’s own code changes without a tap. The card still renders — it’ll say "committed by autopilot".'}
                </span>
              </span>
              <button
                type="button"
                role="switch"
                aria-checked={draft.auto_commit}
                aria-label="Auto-approve this thread's own commits"
                disabled={draft.mode !== 'auto'}
                onClick={() => setDraft(d => ({ ...d, auto_commit: !d.auto_commit }))}
                className={clsx(
                  'relative inline-flex h-5 w-9 shrink-0 items-center rounded-full transition-colors',
                  draft.auto_commit ? 'bg-echo' : 'bg-line',
                  draft.mode !== 'auto' && 'opacity-50',
                )}
              >
                <span className={clsx(
                  'inline-block h-3.5 w-3.5 transform rounded-full bg-white shadow transition-transform',
                  draft.auto_commit ? 'translate-x-5' : 'translate-x-1',
                )} />
              </button>
            </div>

            {/* Posture. The prompt is generated so nobody has to write one,
                and editable because a generated one is only ever a guess at
                how this thread should sound. */}
            <div>
              <span className="block text-[12px] font-medium text-ink">Personality</span>
              <select
                value={draft.persona}
                onChange={e => void pickPersona(e.target.value as AutopilotPersona)}
                className="mt-1 w-full rounded-card border border-line bg-paper px-2 py-1 text-[13px] text-ink"
              >
                {PERSONAS.map(p => (
                  <option key={p.slug} value={p.slug}>{p.label} — {p.blurb}</option>
                ))}
              </select>
              {pendingPersona && (
                <div className="mt-1 rounded-card border border-amber/40 bg-bubble p-2 text-[11px] text-ink">
                  Replace the prompt you edited?
                  <span className="mt-1 flex gap-2">
                    <button
                      type="button"
                      className="rounded-pill bg-blue px-2 py-0.5 text-[11px] text-on-blue"
                      onClick={() => void loadPersona(pendingPersona)}
                    >
                      Replace
                    </button>
                    <button
                      type="button"
                      className="rounded-pill bg-paper px-2 py-0.5 text-[11px] text-ink ring-1 ring-inset ring-line"
                      onClick={() => {
                        setDraft(d => ({ ...d, persona: pendingPersona }))
                        setPendingPersona(null)
                      }}
                    >
                      Keep mine
                    </button>
                  </span>
                </div>
              )}
              <textarea
                rows={4}
                value={draft.prompt}
                placeholder={generating ? 'Writing a prompt for this thread…' : 'How should it sound?'}
                onChange={e => setDraft(d => ({ ...d, prompt: e.target.value, prompt_edited: true }))}
                className="mt-1 w-full resize-y rounded-card border border-line bg-paper px-2 py-1 text-[12px] leading-snug text-ink"
              />
              <span className="flex items-center justify-between">
                <span className="text-[11px] text-ink-muted">
                  {draft.prompt_edited ? 'Edited by you' : 'Auto-generated — edit freely'}
                </span>
                {onGeneratePrompt && draft.persona !== 'custom' && (
                  <button
                    type="button"
                    disabled={generating}
                    onClick={() => void loadPersona(draft.persona)}
                    className="text-[11px] text-blue disabled:opacity-60"
                  >
                    {generating ? 'Generating…' : 'Regenerate'}
                  </button>
                )}
              </span>
            </div>

            {/* Seat billing. Rendered even with no seat billing anything —
                disabled with the reason, never hidden, so the setting
                doesn't appear to vanish. */}
            <div className="flex items-start justify-between gap-2">
              <span className="min-w-0">
                <span className="block text-[12px] font-medium text-ink">Only on my Claude seat</span>
                <span className="block text-[11px] text-ink-muted">{seatHint}</span>
              </span>
              <button
                type="button"
                role="switch"
                aria-checked={draft.on_seat}
                aria-label="Only run while my Claude seat is paying"
                disabled={seatDisabled}
                onClick={() => setDraft(d => ({ ...d, on_seat: !d.on_seat }))}
                className={clsx(
                  'relative inline-flex h-5 w-9 shrink-0 items-center rounded-full transition-colors',
                  draft.on_seat ? 'bg-echo' : 'bg-line',
                  seatDisabled && 'opacity-50',
                )}
              >
                <span className={clsx(
                  'inline-block h-3.5 w-3.5 transform rounded-full bg-white shadow transition-transform',
                  draft.on_seat ? 'translate-x-5' : 'translate-x-1',
                )} />
              </button>
            </div>
            <div className={clsx('flex items-start justify-between gap-2 pl-3',
              !draft.on_seat && 'opacity-50')}>
              <span className="min-w-0">
                <span className="block text-[12px] font-medium text-ink">Start again when the seat frees up</span>
                <span className="block text-[11px] text-ink-muted">
                  {draft.resume
                    ? 'Pauses at the seat limit, resumes by itself'
                    : draft.mode === 'auto'
                      ? 'Hitting the limit drops this thread to drafts mode'
                      : 'Hitting the limit switches autopilot off here'}
                </span>
              </span>
              <button
                type="button"
                role="switch"
                aria-checked={draft.resume}
                aria-label="Start again when the seat frees up"
                disabled={!draft.on_seat}
                onClick={() => setDraft(d => ({ ...d, resume: !d.resume }))}
                className={clsx(
                  'relative inline-flex h-5 w-9 shrink-0 items-center rounded-full transition-colors',
                  draft.resume ? 'bg-echo' : 'bg-line',
                  !draft.on_seat && 'opacity-50',
                )}
              >
                <span className={clsx(
                  'inline-block h-3.5 w-3.5 transform rounded-full bg-white shadow transition-transform',
                  draft.resume ? 'translate-x-5' : 'translate-x-1',
                )} />
              </button>
            </div>

            {notice && (
              <p role="status" className="rounded-card border border-amber/40 p-2 text-[11px] text-ink">
                {notice}
              </p>
            )}

            <button
              type="button"
              disabled={busy}
              onClick={() => void apply(true, draft.mode, {
                minutes: draft.minutes,
                max_streak: draft.max_streak,
                on_seat: draft.on_seat,
                resume: draft.resume,
                persona: draft.persona,
                prompt: draft.prompt,
                prompt_edited: draft.prompt_edited,
                auto_commit: draft.auto_commit,
              })}
              className={clsx(
                'w-full rounded-pill px-3 py-1.5 text-[13px] font-medium disabled:opacity-60',
                draft.mode === 'auto' ? 'rainbow-wheel text-white' : 'bg-blue text-on-blue',
              )}
            >
              {busy ? 'Saving…' : shownOn ? 'Save' : 'Start autopilot'}
            </button>
            {shownOn && (
              <button
                type="button"
                disabled={busy}
                onClick={() => void apply(false)}
                className="w-full border-t border-line pt-2 text-[12px] text-ink-muted hover:text-ink disabled:opacity-60"
              >
                Turn off autopilot
              </button>
            )}
          </div>
        </div>,
        document.body,
      )}
      {notice && rect && !menuOpen && !panelOpen && createPortal(
        <div
          role="status"
          className="fixed z-[100] w-64 overflow-y-auto overscroll-contain rounded-card border border-amber/40 bg-paper p-3 text-[12px] text-ink shadow-lift"
          style={rect}
        >
          {notice}
        </div>,
        document.body,
      )}
    </>
  )
}
