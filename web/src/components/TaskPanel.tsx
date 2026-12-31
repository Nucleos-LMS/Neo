import { useEffect } from 'react'
import { neoLinkProps } from './LinkLongPress'
import { createPortal } from 'react-dom'
import { useNavigate } from 'react-router-dom'
import { ArrowsOutSimple, Sparkle, X } from '@phosphor-icons/react'
import { TaskChatPage } from '../pages/TaskChatPage'
import { expandUrl, type HeaderAction } from '../lib/headerExpand'

/**
 * Padding the host page adds while the panel is open so the content shifts
 * left instead of being covered — must stay in lockstep with the panel width
 * classes below (width + right offset + gutter).
 */
export const TASK_PANEL_CLEARANCE =
  'sm:pr-[25rem] lg:pr-[28.5rem] xl:pr-[33rem]'

/**
 * Inline task chat, without leaving the current page. Renders the full task
 * thread (live polling, draft cards, composer — everything TaskChatPage does)
 * docked to the right on desktop, as a bottom sheet on phones.
 *
 * Born from the owner's feedback: "Reply with Neo" yanked you off
 * the Home dashboard into another tab — poor usability. Then round two:
 * the first fix was a MODAL slide-over that dimmed and blocked
 * the whole dashboard — just as bad. Now the desktop panel is NON-MODAL:
 * no backdrop, no scroll lock, the dashboard shifts left (the host page adds
 * TASK_PANEL_CLEARANCE) and stays fully usable while the thread runs. Phones
 * keep the modal bottom sheet — there's no room to split a phone screen.
 */
export function TaskPanel({
  taskNumber,
  title,
  onClose,
}: {
  taskNumber: number
  /** Context line for the panel header, e.g. the email subject being replied to. */
  title?: string
  onClose: () => void
}) {
  const navigate = useNavigate()
  // "Open full view", optionally followed by a header action the sheet cannot
  // show (workers panel, browser pane, pin dock — they paint under it). The
  // full page reads ?open= once and runs the same tap.
  const expand = (action?: HeaderAction) => {
    onClose()
    navigate(action ? expandUrl(taskNumber, action) : `/tasks/${taskNumber}`)
  }

  // Escape closes. Scroll lock is PHONE-ONLY (the sheet is modal there);
  // the desktop panel is non-modal, so the page behind must keep scrolling.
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

  return createPortal(
    // pointer-events-none wrapper: on desktop everything outside the panel
    // stays clickable — only the panel (and the phone backdrop) catch input.
    // task-panel-root (index.css) sizes it on a phone to the same visible
    // area #root gets, so the composer rides on the iOS keyboard.
    <div
      className="task-panel-root pointer-events-none z-[60]"
      role="dialog"
      aria-label={title || `Task #${taskNumber}`}
    >
      {/* Phone-only click-away backdrop; desktop has none (non-modal). */}
      <button
        type="button"
        aria-label="Close panel"
        onClick={onClose}
        className="task-panel-backdrop pointer-events-auto absolute inset-0 cursor-default bg-black/45 backdrop-blur-[2px] sm:hidden"
      />
      <div
        className={
          'task-panel-sheet pointer-events-auto absolute flex flex-col overflow-hidden border-line/80 bg-canvas shadow-lift ' +
          // Phone: bottom sheet. Desktop: docked right column (page shifts left).
          'inset-x-0 bottom-0 top-[7dvh] rounded-t-3xl border-t ' +
          'sm:inset-y-3 sm:left-auto sm:right-3 sm:top-3 sm:rounded-3xl sm:border ' +
          'sm:w-[24rem] lg:w-[27.5rem] xl:w-[32rem]'
        }
      >
        <header className="edge-solid flex items-center gap-3 border-b border-line bg-surface/80 px-4 py-3 backdrop-blur-xl">
          <span className="grid h-8 w-8 shrink-0 place-items-center rounded-full bg-blue-soft text-blue-deep">
            <Sparkle size={15} weight="fill" />
          </span>
          <div className="min-w-0 flex-1">
            <p className="truncate text-[14px] font-semibold text-ink">
              {title || `Task #${taskNumber}`}
            </p>
            <p className="text-2xs text-ink-muted">
              Neo thread · nothing sends without your approval
            </p>
          </div>
          <button
            type="button"
            title="Open full view"
            aria-label="Open full view"
            onClick={() => expand()}
            {...neoLinkProps(`/tasks/${taskNumber}`, `Thread #${taskNumber}`)}
            className="shrink-0 rounded-pill p-2 text-ink-soft transition-colors hover:bg-bubble hover:text-ink"
          >
            <ArrowsOutSimple size={16} weight="bold" />
          </button>
          <button
            type="button"
            title="Close"
            aria-label="Close"
            onClick={onClose}
            className="shrink-0 rounded-pill p-2 text-ink-soft transition-colors hover:bg-bubble hover:text-ink"
          >
            <X size={16} weight="bold" />
          </button>
        </header>
        <div className="min-h-0 flex-1">
          <TaskChatPage taskNumber={String(taskNumber)} embedded onExpandAndRun={expand} />
        </div>
      </div>
    </div>,
    document.body,
  )
}
