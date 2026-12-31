import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import clsx from 'clsx'
import { CaretDown, CaretRight, Desktop, Gear, X } from '@phosphor-icons/react'
import { ApiError, getTaskWorkers } from '../../lib/api'
import { backgroundWorkCount, setBackgroundWork } from './backgroundWork'
import type { TaskWorkerItem, TaskWorkers } from '../../lib/api'
import { usd } from '../../pages/bots/format'
import {
  BADGE_POLL_MS, KIND_LABEL, PANEL_POLL_MS, panelState, relSecs, workerBadge, workerStatusMeta,
} from './model'
import { releaseWorkerDock, setWorkerDockTask, useWorkerDockSlot } from './WorkerDock'
import { WorkerDetail } from './WorkerDetail'
import { WorkerStop } from './WorkerStop'
import type { HeaderExpandProps } from '../../lib/headerExpand'
import { HeartbeatStrip, ModelChip, heartbeatSummary } from './WorkerActivity'

/**
 * THE WORKER PANEL (Avery: "tasks have browser tabs and
 * devices which can be viewed per thread, and they have workers. There should
 * be an icon to open a worker panel in a task and it can look like the Neo
 * bot team cards").
 *
 * A header button with a live count badge opens a NON-MODAL panel docked on
 * the right on desktop (the thread stays usable beside it) and a bottom
 * sheet on phone width. Tiles reuse the TeamGrid tile look. Polls every 5s
 * while open and visible, every 30s for the badge while closed.
 */

/** Poll getTaskWorkers on an interval, only while the page is visible.
 *  A 404/405 (an older server) stops polling and reports `missing`. */
export function useTaskWorkers(taskNumber: number, ms: number) {
  const [data, setData] = useState<TaskWorkers | null>(null)
  const [missing, setMissing] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const tickRef = useRef<() => void>(() => {})

  useEffect(() => {
    let alive = true
    let timer: ReturnType<typeof setTimeout> | undefined
    const visible = () => typeof document === 'undefined' || document.visibilityState !== 'hidden'
    const tick = async () => {
      if (!alive || !visible()) return
      try {
        const v = await getTaskWorkers(taskNumber)
        if (!alive) return
        setData(v)
        setError(null)
      } catch (e) {
        if (!alive) return
        if (e instanceof ApiError && (e.status === 404 || e.status === 405)) { setMissing(true); return }
        setError(e instanceof Error ? e.message : 'Could not refresh.')
      }
      if (alive) { if (timer) clearTimeout(timer); timer = setTimeout(tick, ms) }
    }
    tickRef.current = () => { if (timer) clearTimeout(timer); void tick() }
    const onVis = () => { if (visible()) tickRef.current() }
    document.addEventListener('visibilitychange', onVis)
    void tick()
    return () => {
      alive = false
      if (timer) clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVis)
    }
  }, [taskNumber, ms])

  const refresh = useCallback(() => tickRef.current(), [])
  return { data, missing, error, refresh }
}

function useIsPhone(): boolean {
  const q = '(max-width: 639px)'
  const get = () => typeof window !== 'undefined' && !!window.matchMedia && window.matchMedia(q).matches
  const [phone, setPhone] = useState(get)
  useEffect(() => {
    if (!window.matchMedia) return
    const m = window.matchMedia(q)
    const on = () => setPhone(m.matches)
    m.addEventListener?.('change', on)
    return () => m.removeEventListener?.('change', on)
  }, [])
  return phone
}

export function WorkerHeaderButton({
  taskNumber, expand, autoRun, onAutoRan,
}: { taskNumber: number } & HeaderExpandProps) {
  const [open, setOpen] = useState(false)
  // Arrived from the task sheet (?open=workers): open the panel the
  // tap in the sheet could not show (it paints under the sheet).
  useEffect(() => {
    if (autoRun !== 'workers') return
    setOpen(true)
    onAutoRan?.()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoRun])
  const { data, missing, error, refresh } = useTaskWorkers(taskNumber, open ? PANEL_POLL_MS : BADGE_POLL_MS)
  // Tell the layout frame to reserve the docked column (desktop) while open.
  useEffect(() => {
    if (open && !missing) setWorkerDockTask(taskNumber)
    else releaseWorkerDock(taskNumber)
  }, [open, missing, taskNumber])
  useEffect(() => () => releaseWorkerDock(taskNumber), [taskNumber])
  // The status pill reads this: a live job means the thread isn't "done".
  useEffect(() => {
    setBackgroundWork(taskNumber, backgroundWorkCount(data))
  }, [data, taskNumber])
  useEffect(() => () => setBackgroundWork(taskNumber, 0), [taskNumber])
  if (missing) return null
  const badge = workerBadge(data)
  const label = badge.label
  return (
    <>
      <button
        type="button"
        data-worker-btn=""
        data-badge-tone={badge.tone}
        aria-label={label}
        aria-expanded={open}
        title={label}
        data-expands={expand ? '' : undefined}
        onClick={() => (expand ? expand('workers') : setOpen(o => !o))}
        className={clsx(
          'relative flex h-9 w-9 shrink-0 items-center justify-center rounded-pill transition-colors sm:h-6 sm:w-6',
          'focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
          open ? 'bg-bubble text-ink' : 'text-ink-muted hover:bg-bubble hover:text-ink',
        )}
      >
        <Gear size={14} weight={badge.count ? 'fill' : 'regular'} />
        {(badge.count > 0 || badge.tone === 'alert') && (
          <span
            data-worker-badge={badge.tone}
            className={clsx(
              'absolute right-0 top-0.5 flex h-3.5 min-w-3.5 items-center justify-center rounded-full px-[3px] text-[9px] font-bold leading-none ring-2 ring-canvas tnum sm:-right-1 sm:-top-1',
              badge.tone === 'alert' ? 'bg-orange text-on-orange' : 'bg-blue text-on-blue',
            )}
          >
            {badge.count > 0 ? badge.count : '!'}
          </span>
        )}
      </button>
      {open && (
        <WorkerPanel
          taskNumber={taskNumber}
          data={data}
          error={error}
          onClose={() => setOpen(false)}
          onChanged={refresh}
        />
      )}
    </>
  )
}

export function WorkerPanel({
  taskNumber, data, error, onClose, onChanged,
}: {
  taskNumber: number
  data: TaskWorkers | null
  error?: string | null
  onClose: () => void
  onChanged?: () => void
}) {
  const phone = useIsPhone()
  // Desktop: the frame's in-flow column (WorkerDock) when there is one, so
  // the thread SHIFTS instead of being covered. Fallback (no frame, e.g. an
  // embedded split pane): the old fixed edge panel.
  const slot = useWorkerDockSlot()
  const docked = !phone && slot != null
  const [showDone, setShowDone] = useState(false)
  const state = panelState(data)
  const now = data?.now ?? Date.now() / 1000

  // The drill-in: a tile opens its worker's detail in place of
  // the list; Back or Escape returns to the list and focus to that tile.
  const [openId, setOpenId] = useState<string | null>(null)
  const openRef = useRef<string | null>(null)
  openRef.current = openId
  const tileRefs = useRef(new Map<string, HTMLButtonElement>())
  const refocus = useRef<string | null>(null)
  const back = useCallback(() => {
    refocus.current = openRef.current
    setOpenId(null)
  }, [])
  useEffect(() => {
    if (openId || !refocus.current) return
    const id = refocus.current
    refocus.current = null
    // The tile may sit in the collapsed Finished list: make sure it renders.
    if (!tileRefs.current.get(id)) setShowDone(true)
    requestAnimationFrame(() => tileRefs.current.get(id)?.focus())
  }, [openId])
  const registerTile = useCallback((id: string, el: HTMLButtonElement | null) => {
    if (el) tileRefs.current.set(id, el)
    else tileRefs.current.delete(id)
  }, [])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      if (openRef.current) { back(); return }
      onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose, back])
  const openItem = openId ? (data?.items ?? []).find(i => i.id === openId) ?? null : null

  const body = (
    <>
      {phone && <div className="fixed inset-0 z-40 bg-black/30" aria-hidden onClick={onClose} data-testid="worker-backdrop" />}
      <aside
        role={phone ? 'dialog' : 'complementary'}
        aria-modal={phone ? true : undefined}
        aria-label={`Workers for task ${taskNumber}`}
        data-testid="worker-panel"
        data-docked={docked ? 'true' : 'false'}
        className={clsx(
          'flex flex-col border-line bg-surface text-ink',
          docked
            ? 'h-full w-full border-l'
            : phone
              ? 'fixed inset-x-0 bottom-0 z-50 max-h-[80vh] rounded-t-card border-t pb-[env(safe-area-inset-bottom)] shadow-soft'
              : 'fixed bottom-0 right-0 top-0 z-50 w-[23rem] border-l shadow-soft',
        )}
      >
        <header className="flex items-center gap-2 border-b border-line px-4 py-3">
          <h2 className="text-[15px] font-semibold">Workers</h2>
          <span className="text-2xs text-ink-muted">#{taskNumber}</span>
          {state.kind === 'list' && (
            <span className="text-2xs text-ink-muted">
              {state.live.length} live{state.finished.length ? `, ${state.finished.length} finished` : ''}
            </span>
          )}
          <button
            type="button"
            onClick={onClose}
            aria-label="Close workers panel"
            className="ml-auto flex h-8 w-8 items-center justify-center rounded-pill text-ink-muted hover:bg-bubble hover:text-ink"
          >
            <X size={16} />
          </button>
        </header>
        <div className="flex-1 overflow-y-auto p-3">
          {error && <p className="mb-2 text-2xs text-amber-deep">Live view paused: {error}</p>}
          {!openId && state.kind === 'loading' && (
            <div className="grid gap-2" aria-hidden>
              {[0, 1].map(i => <div key={i} className="h-24 animate-pulse rounded-card bg-bubble" />)}
            </div>
          )}
          {!openId && state.kind === 'scan_failed' && (
            <p className="rounded-card border border-amber p-3 text-[13px] text-ink-soft" data-testid="worker-scan-failed">
              Could not read worker state
            </p>
          )}
          {!openId && state.kind === 'empty' && (
            <p className="p-2 text-[13px] text-ink-muted" data-testid="worker-empty">No workers running</p>
          )}
          {openId && (
            <WorkerDetail
              taskNumber={taskNumber}
              workerId={openId}
              fallback={openItem}
              tick={data?.now}
              onBack={back}
              onChanged={onChanged}
            />
          )}
          {!openId && state.kind === 'list' && (
            <>
              {state.live.length === 0 ? (
                <p className="p-2 text-[13px] text-ink-muted" data-testid="worker-empty">No workers running</p>
              ) : (
                <ul className="grid gap-2" data-testid="worker-live">
                  {state.live.map(w => (
                    <WorkerTile key={w.id} w={w} now={now} taskNumber={taskNumber} onChanged={onChanged} onOpen={setOpenId} registerTile={registerTile} />
                  ))}
                </ul>
              )}
              {state.finished.length > 0 && (
                <div className="mt-3">
                  <button
                    type="button"
                    onClick={() => setShowDone(s => !s)}
                    aria-expanded={showDone}
                    data-testid="worker-finished-toggle"
                    className="flex w-full items-center gap-1 rounded-pill px-1 py-1 text-[12px] font-semibold uppercase tracking-wide text-ink-soft hover:text-ink"
                  >
                    {showDone ? <CaretDown size={12} /> : <CaretRight size={12} />}
                    Finished ({state.finished.length})
                  </button>
                  {showDone && (
                    <ul className="mt-1 grid gap-2" data-testid="worker-finished">
                      {state.finished.map(w => (
                        <WorkerTile key={w.id} w={w} now={now} taskNumber={taskNumber} onChanged={onChanged} onOpen={setOpenId} registerTile={registerTile} />
                      ))}
                    </ul>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      </aside>
    </>
  )
  return typeof document !== 'undefined' ? createPortal(body, docked && slot ? slot : document.body) : body
}

export function WorkerTile({
  w, now, taskNumber, onChanged, onOpen, registerTile,
}: {
  w: TaskWorkerItem
  now: number
  taskNumber: number
  onChanged?: () => void
  /** Open this worker's detail (the drill-in). */
  onOpen?: (id: string) => void
  registerTile?: (id: string, el: HTMLButtonElement | null) => void
}) {
  const meta = workerStatusMeta(w.status)
  const chip = [w.device, w.tab].filter(Boolean).join(' · ')
  const ref = useCallback((el: HTMLButtonElement | null) => registerTile?.(w.id, el), [registerTile, w.id])
  const head = (
    <>
      <span className="flex items-center gap-1.5">
        <span aria-hidden className="relative flex size-2 shrink-0">
          {meta.pulse && <span className="absolute inline-flex size-full animate-ping rounded-full bg-blue opacity-50 motion-reduce:hidden" />}
          <span className={clsx('relative inline-flex size-2 rounded-full', meta.dot)} />
        </span>
        <span className="truncate text-[11px] font-semibold uppercase tracking-wide text-ink-soft" data-testid="tile-status">
          {meta.label}
        </span>
        <span className="ml-auto flex items-center gap-1">
          <span className="rounded-pill bg-bubble px-1.5 text-[10px] font-medium leading-4 text-ink-soft">
            {KIND_LABEL[w.kind] ?? w.kind}
          </span>
          {onOpen && <CaretRight size={12} aria-hidden className="text-ink-muted" />}
        </span>
      </span>
      <span className="mt-1 line-clamp-2 break-words text-[13px] font-semibold leading-snug text-ink">{w.name}</span>
      {w.last_line && (
        <span className="mt-1 line-clamp-2 break-words font-mono text-[11.5px] leading-snug text-ink-soft" data-testid="tile-last-line">
          {w.last_line}
        </span>
      )}
    </>
  )

  return (
    <li
      data-testid={`worker-tile-${w.id}`}
      data-status={w.status}
      title={heartbeatSummary(w.heartbeat) ?? undefined}
      className={clsx('relative flex flex-col overflow-hidden rounded-card border', meta.border)}
    >
      {onOpen ? (
        <button
          ref={ref}
          type="button"
          onClick={() => onOpen(w.id)}
          aria-label={`Details: ${w.name}, ${meta.label}`}
          data-testid="worker-open"
          className="relative flex flex-col rounded-card px-2.5 pt-2.5 text-left hover:bg-bubble/50 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
        >
          {head}
        </button>
      ) : (
        <div className="relative flex flex-col px-2.5 pt-2.5">{head}</div>
      )}
      <span className="relative mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 px-2.5 pb-2.5 text-[11px] text-ink-muted tnum">
        <ModelChip model={w.model} />
        {chip && (
          <span className="inline-flex items-center gap-1 rounded-pill bg-bubble px-1.5 text-[10px] font-medium leading-4 text-ink-soft" data-testid="tile-device">
            <Desktop size={10} /> {chip}
          </span>
        )}
        {(w.last_activity_at || w.started_at) && (
          <span title={new Date((w.last_activity_at || w.started_at || 0) * 1000).toLocaleString()}>
            {relSecs(w.last_activity_at || w.started_at, now)}
          </span>
        )}
        {w.cost_usd != null && (
          <span
            title={w.cost_note ?? undefined}
            aria-label={`${w.cost_lower_bound ? 'at least ' : ''}${usd(w.cost_usd)} in Claude calls${w.cost_note ? `. ${w.cost_note}` : ''}`}
            data-testid="tile-cost"
          >
            {w.cost_lower_bound ? '≥ ' : ''}{usd(w.cost_usd)}
          </span>
        )}
        <WorkerStop w={w} taskNumber={taskNumber} onChanged={onChanged} />
      </span>
      <HeartbeatStrip
        compact
        hb={w.heartbeat}
        tone={w.status === 'possibly_hung' ? 'text-amber' : meta.live ? 'text-blue' : 'text-ink-muted'}
      />
    </li>
  )
}
