import type { TaskWorkerHeartbeat, TaskWorkerModel } from '../../lib/api'
import { HEARTBEAT_MIN_EVENTS, heartbeatEvents, heartbeatPath, heartbeatSummary, modelChipText, modelTitle } from './model'

/* The worker panel's model chip and heartbeat strip. */

export function ModelChip({ model, className }: { model: TaskWorkerModel | null | undefined; className?: string }) {
  const text = modelChipText(model)
  if (!text) return null
  return (
    <span
      title={modelTitle(model)}
      data-testid="tile-model"
      data-requested={model?.requested ? 'true' : 'false'}
      className={
        'inline-flex items-center rounded-pill bg-bubble px-1.5 text-[10px] font-medium leading-4 text-ink-soft'
        + (model?.requested ? ' italic' : '') + (className ? ` ${className}` : '')
      }
    >
      {text}
    </span>
  )
}

/** The heartbeat as its own full-width row with a fixed height, never a
 *  background (behind the content it read as a faint sliver at the right
 *  edge). Hidden below HEARTBEAT_MIN_EVENTS; the Activity row / tile title
 *  carries the count. The detail header draws it h-8; a tile draws the same
 *  strip compact (h-5) along its bottom edge. Decorative (aria-hidden). */
export function HeartbeatStrip({ hb, tone = 'text-blue', compact = false }: { hb: TaskWorkerHeartbeat | null | undefined; tone?: string; compact?: boolean }) {
  if (!hb || heartbeatEvents(hb) < HEARTBEAT_MIN_EVENTS) return null
  const d = heartbeatPath(hb)
  if (!d) return null
  const svg = (
    <svg
      aria-hidden
      data-testid={compact ? 'tile-heartbeat' : 'detail-heartbeat'}
      viewBox={`0 0 ${hb.counts.length} 100`}
      preserveAspectRatio="none"
      className={`${compact ? 'h-5' : 'relative mt-2 h-8'} block w-full border-b border-current opacity-40 ${tone}`}
    >
      <path d={d} fill="currentColor" />
    </svg>
  )
  // A tile insets it like its text, with the same baseline, so a worker that
  // only just woke up still reads as a 30-minute timeline, not an edge sliver.
  return compact ? <div aria-hidden className="pointer-events-none -mt-1 shrink-0 px-2.5 pb-2.5">{svg}</div> : svg
}

export { heartbeatSummary }
