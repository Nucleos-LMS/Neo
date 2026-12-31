import { useEffect, useRef } from 'react'
import clsx from 'clsx'
import { Globe } from '@phosphor-icons/react'
import { usePaneBadge } from '../../hooks/usePaneBadge'
import { getBrowserPane, openFreshThreadBrowser, openThreadBrowser, useBrowserPane } from '../../lib/browserPane'

const getBrowserPaneTask = () => getBrowserPane()?.task
import { getPaneBadge, type PaneBadge } from '../../lib/api'
import type { HeaderExpandProps } from '../../lib/headerExpand'

/**
 * THE BROWSER BUTTON in the thread header: reaching the browser pane must not
 * need the model to emit a card. A background Pane Pilot can start a
 * browser on a paired laptop and stop on a password page; the thread has to
 * offer a way into it from any other device.
 *
 * ALWAYS shown (the
 * first version hid itself until the server reported a session, so a fresh
 * thread had no header control into the browser at all):
 *  - IDLE (no server session, pane not open here): a plain muted globe; a tap
 *    opens a FRESH pane for this thread exactly as clicking an outside link
 *    does (openFreshThreadBrowser).
 *  - SESSION (live or parked pane, a tab the thread owns, a pilot run) — or
 *    this window already has the pane open: a tap attaches to that same
 *    session (takeover), never a new browser. The dot says who has it:
 *    orange "needs you", blue Neo driving.
 */
export function BrowserHeaderButton({
  taskNumber, expand, autoRun, onAutoRan,
}: { taskNumber: number } & HeaderExpandProps) {
  const badge = usePaneBadge(taskNumber)
  const pane = useBrowserPane()
  const local = pane?.task === Number(taskNumber)
  const idle = !badge?.session && !local
  const state: PaneBadge['state'] = idle ? 'idle' : badge?.session ? badge.state : 'you'
  const needs = state === 'needs_you'
  const neo = state === 'neo'
  const label = idle
    ? 'Open browser'
    : needs
      ? 'Browser: needs you'
      : neo
        ? 'Browser: Neo is driving'
        : 'Browser'
  const where = !idle && badge?.device ? ` on ${badge.device}` : ''
  const title = idle ? 'Open browser' : `${label}${where} (tap to open)`
  // The tap's own decision, shared by the button and the expand-then-act
  // arrival: a session → attach to it; none → a fresh pane.
  const activate = (b: PaneBadge | null) => {
    const isLocal = getBrowserPaneTask() === Number(taskNumber)
    if (!b?.session && !isLocal) openFreshThreadBrowser(taskNumber)
    else openThreadBrowser(taskNumber, b?.session ? b : null)
  }
  // Arrived from the sheet (?open=browser): the badge poll may not have
  // answered yet, and null would read as "idle" — ask the server once, then
  // run the same tap.
  const ranRef = useRef(false)
  useEffect(() => {
    if (autoRun !== 'browser' || ranRef.current) return
    let alive = true
    void (async () => {
      let b: PaneBadge | null = null
      try {
        const r = await getPaneBadge(taskNumber)
        b = r && typeof r === 'object' ? r : null
      } catch {
        /* no answer: treat as idle — a fresh pane is still the browser */
      }
      if (!alive || ranRef.current) return
      ranRef.current = true
      activate(b)
      onAutoRan?.()
    })()
    return () => {
      alive = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoRun, taskNumber])
  return (
    <button
      type="button"
      data-browser-btn=""
      data-state={state ?? 'you'}
      aria-label={label}
      title={title}
      data-expands={expand ? '' : undefined}
      onClick={() => (expand ? expand('browser') : activate(badge))}
      className={clsx(
        'relative flex h-9 shrink-0 items-center justify-center gap-1 rounded-pill transition-colors sm:h-6',
        'focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
        needs
          ? // Phone: a 28px orange disk inside the 36px hit box (a full
          // 36px disk dwarfed the 15px icons beside it at 390px; the label
          // would cover the tools row); sm+: the full "Needs you" pill.
          'w-9 text-2xs font-semibold text-on-orange hover:opacity-90 sm:w-auto sm:bg-orange sm:px-2'
          : 'w-9 text-ink-muted hover:bg-bubble hover:text-ink sm:w-6',
      )}
    >
      {needs ? (
        <span className="flex h-7 w-7 items-center justify-center rounded-full bg-orange sm:contents">
          <Globe size={14} weight="fill" />
        </span>
      ) : (
        <Globe size={14} weight={neo ? 'fill' : 'regular'} />
      )}
      {needs && <span className="hidden sm:inline">Needs you</span>}
      {neo && (
        <span
          aria-hidden="true"
          data-browser-dot="neo"
          className="absolute right-1 top-1 h-2 w-2 animate-pulse rounded-full bg-blue ring-2 ring-canvas sm:-right-0.5 sm:-top-0.5"
        />
      )}
    </button>
  )
}

/**
 * The one-tap way in under a Pane Pilot stop that needs the
 * human: the thread message itself carries "Open browser", no model-emitted
 * card required. Opens the thread's existing session (same as the header).
 */
export function PilotNeedsYouAction({
  taskNumber,
  ask,
  url,
  tab = '',
}: {
  taskNumber: number
  ask: string
  url: string
  /** The tab the pilot drove (from the message's "Tab:"): open exactly it. */
  tab?: string
}) {
  return (
    <div data-pilot-needs-you="" className="flex justify-end px-4 pt-1 sm:px-8">
      <div className="flex max-w-[36rem] items-center gap-2 rounded-card border border-orange/40 bg-paper px-3 py-2">
        <Globe size={16} weight="fill" className="shrink-0 text-orange" />
        <div className="min-w-0 flex-1 text-2xs text-ink-soft">
          <div className="font-medium text-ink">The browser needs you</div>
          <div className="line-clamp-2" title={ask}>{ask}</div>
        </div>
        <button
          type="button"
          onClick={() => openThreadBrowser(taskNumber, url || tab ? { url, tab } : null)}
          className="shrink-0 rounded-pill bg-blue px-3 py-1.5 text-2xs font-semibold text-on-blue hover:opacity-90 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
        >
          Open browser
        </button>
      </div>
    </div>
  )
}
