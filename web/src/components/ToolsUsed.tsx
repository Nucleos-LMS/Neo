import { useLayoutEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { Wrench } from '@phosphor-icons/react'
import type { ToolChip } from '../lib/api'

/**
 * Tiny "N tools" strip with each app's real logo. Hover (desktop) or tap
 * (touch) an icon to see its name. Accumulated server-side, so it only grows
 * as Neo uses more tools on a task.
 *
 * Phone (below sm): the "N tools" text is hidden and the strip shows only
 * WHOLE logos that fit the width it is given; the rest collapse into a "+N"
 * chip. It used to clip mid-word next to the Phoenix/globe/gear cluster and
 * leave a bare "1" / "2 too" that read as a Phoenix count. The
 * row's title/aria-label always reads "N tools used". Desktop unchanged.
 */
const SLOT = 16 // size-3.5 logo (14px) + gap-0.5 (2px)
const CHIP = 30 // "+NN" chip incl. its margin
/** `fitWhole`: opt-in phone behaviour above (the task header passes it; the
 *  message and task-list strips keep the plain strip everywhere). */
/** `iconsOnly`: drop the "N tools" text (the task-list meta row; the count
 *  stays in title/aria-label). */
export function ToolsUsed({ tools, className, fitWhole, iconsOnly }: { tools?: ToolChip[]; className?: string; fitWhole?: boolean; iconsOnly?: boolean }) {
  const [open, setOpen] = useState<string | null>(null)
  // Logos load from /api/logo/{domain}; on a miss (404) fall back to a letter badge.
  const [failed, setFailed] = useState<Set<string>>(new Set())
  const rootRef = useRef<HTMLSpanElement>(null)
  // Whole logos that fit on a phone; null = not narrow (desktop) or unmeasured.
  const [fit, setFit] = useState<number | null>(null)
  const count = tools?.length ?? 0
  useLayoutEffect(() => {
    const el = rootRef.current
    if (!fitWhole || !el || typeof window === 'undefined') return
    const mq = window.matchMedia?.('(max-width: 639.98px)')
    const measure = () => {
      if (!mq?.matches) { setFit(null); return }
      setFit(Math.max(0, Math.floor((el.clientWidth + 2) / SLOT)))
    }
    measure()
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(measure) : null
    ro?.observe(el)
    mq?.addEventListener?.('change', measure)
    return () => { ro?.disconnect(); mq?.removeEventListener?.('change', measure) }
  }, [count, fitWhole])
  if (!tools || tools.length === 0) return null
  const label = `${tools.length} tool${tools.length === 1 ? '' : 's'} used`
  let shown = tools.slice(0, 6)
  let more = 0
  if (fitWhole && fit !== null) {
    // Narrow: every tool counts toward the chip, not just the first six.
    const width = fit * SLOT // px the strip has, rounded to whole slots
    if (tools.length * SLOT <= width) {
      shown = tools
    } else {
      const n = Math.max(0, Math.floor((width - CHIP) / SLOT))
      shown = tools.slice(0, n)
      more = tools.length - n
    }
  }
  return (
    <span
      ref={rootRef}
      role={fitWhole || iconsOnly ? 'group' : undefined}
      title={fitWhole || iconsOnly ? label : undefined}
      aria-label={fitWhole || iconsOnly ? label : undefined}
      data-tools-fit={fitWhole ? (fit ?? undefined) : undefined}
      className={clsx(
        'inline-flex flex-nowrap items-center gap-1 text-2xs text-ink-muted',
        // Phone: take the space the strip is given (measured) and never
        // paint past it; sm+ sizes to content as before.
        fitWhole && 'min-w-0 flex-1 overflow-hidden sm:flex-none sm:overflow-visible',
        className,
      )}
    >
      {/* nowrap: "6 tools" was line-breaking between the number and the word
          in the narrow header column. Phone hides the text. */}
      {!iconsOnly && <span aria-hidden={fitWhole || undefined} className={clsx('shrink-0 whitespace-nowrap tnum', fitWhole && 'hidden sm:inline')}>{tools.length} tool{tools.length === 1 ? '' : 's'}</span>}
      <span className={clsx('flex items-center gap-0.5', fitWhole && 'shrink-0')}>
        {shown.map(t => (
          <span
            key={t.key}
            className="relative inline-flex"
            onMouseEnter={() => setOpen(t.key)}
            onMouseLeave={() => setOpen(null)}
            onClick={e => {
              e.preventDefault()
              e.stopPropagation()
              setOpen(o => (o === t.key ? null : t.key))
            }}
          >
            {t.icon_url && !failed.has(t.key) ? (
              <img
                src={t.icon_url}
                alt={t.label}
                title={t.label}
                className="size-3.5 rounded-[3px] object-contain"
                loading="lazy"
                onError={() => setFailed(s => new Set(s).add(t.key))}
              />
            ) : (
              <span
                title={t.label}
                className="grid size-3.5 place-items-center rounded-[3px] bg-bubble text-[8px] font-semibold text-ink-soft"
              >
                {t.label.charAt(0)}
              </span>
            )}
            {open === t.key && (
              <span className="absolute bottom-full left-1/2 z-30 mb-1 -translate-x-1/2 whitespace-nowrap rounded bg-ink px-1.5 py-0.5 text-[10px] font-medium text-canvas shadow">
                {t.label}
              </span>
            )}
          </span>
        ))}
        {more > 0 && (
          <span
            data-tools-more=""
            aria-hidden
            className="ml-0.5 shrink-0 whitespace-nowrap rounded-[3px] bg-bubble px-1 text-[10px] font-medium leading-[14px] text-ink-soft tnum"
          >
            +{more}
          </span>
        )}
      </span>
    </span>
  )
}

/**
 * Phone (below sm) task-header tools indicator: a small neutral pill, wrench
 * glyph + total, rendered as its OWN flex item in the header action row.
 *
 * Why its own item (attempt 2): inside the star's span the strip
 * got whatever width the shrink-0 button cluster left, which on a 390px phone
 * is exactly the star (36px), so the "+N" chip was clipped to nothing; drawing
 * it over the star instead read as a badge ON the star. Here it is shrink-0,
 * overlaps nothing, and the wrench says "tools" so it can't be taken for a
 * star or Phoenix count. Tap shows which tools. Desktop keeps <ToolsUsed>.
 */
export function ToolsUsedChip({ tools, className }: { tools?: ToolChip[]; className?: string }) {
  const [open, setOpen] = useState(false)
  if (!tools || tools.length === 0) return null
  const label = `${tools.length} tool${tools.length === 1 ? '' : 's'} used`
  return (
    <span className={clsx('relative inline-flex shrink-0', className)}>
      <button
        type="button"
        data-tools-chip=""
        title={label}
        aria-label={label}
        aria-expanded={open}
        onClick={e => { e.preventDefault(); e.stopPropagation(); setOpen(o => !o) }}
        onBlur={() => setOpen(false)}
        className="inline-flex h-5 items-center gap-0.5 whitespace-nowrap rounded-pill bg-bubble px-1.5 text-[11px] font-medium leading-none text-ink-muted tnum"
      >
        <Wrench size={11} aria-hidden="true" />
        <span aria-hidden="true">{tools.length}</span>
      </button>
      {open && (
        <span
          role="tooltip"
          className="absolute left-0 top-full z-30 mt-1 w-max max-w-[220px] whitespace-normal rounded bg-ink px-1.5 py-0.5 text-center text-[10px] font-medium leading-snug text-canvas shadow"
        >
          {tools.map(t => t.label).join(', ')}
        </span>
      )}
    </span>
  )
}
