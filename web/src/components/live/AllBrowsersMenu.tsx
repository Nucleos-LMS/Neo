// The pane's "All browsers" menu: every surface Neo is driving
// for the viewer, each with who drives it ("app sample, task 12") and where
// ("Demo-Laptop", "Home VM on …", "Neo cloud"). Picking one is the
// pane's job (onPick); this only lists. Non-modal: a dropdown under the strip.
import clsx from 'clsx'
import { useEffect, useRef, useState } from 'react'
import { elsewhereCount, surfaceTitle, surfaceWhere, type Surface } from '../../lib/browserSurfaces'

export function AllBrowsersMenu({
  surfaces,
  current,
  onPick,
}: {
  surfaces: Surface[]
  /** The key of the surface the pane is showing now. */
  current: string
  onPick: (s: Surface) => void
}) {
  const [open, setOpen] = useState(false)
  const [note, setNote] = useState('')
  const box = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    if (!open) return
    const away = (e: PointerEvent) => {
      if (box.current && !box.current.contains(e.target as Node)) setOpen(false)
    }
    const esc = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    document.addEventListener('pointerdown', away)
    document.addEventListener('keydown', esc)
    return () => {
      document.removeEventListener('pointerdown', away)
      document.removeEventListener('keydown', esc)
    }
  }, [open])
  const n = elsewhereCount(surfaces)
  const busy = surfaces.some(s => !s.here && s.app && s.live)
  return (
    <div ref={box} className="relative shrink-0">
      <button
        type="button"
        data-testid="pane-all-browsers"
        aria-haspopup="menu"
        aria-expanded={open}
        title="Every browser, VM and device Neo is using for you"
        onClick={() => {
          setNote('')
          setOpen(o => !o)
        }}
        className={clsx(
          'flex items-center gap-1 rounded-pill border px-2 py-1 text-2xs focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
          open ? 'border-blue bg-bubble text-ink' : 'border-line text-ink-soft hover:bg-bubble',
        )}
      >
        {busy && <span aria-hidden className="h-1.5 w-1.5 rounded-full bg-blue" />}
        All browsers{n > 0 ? ` · ${n}` : ''}
      </button>
      {open && (
        <div
          role="menu"
          aria-label="All browsers"
          data-testid="pane-all-browsers-menu"
          className="pin-card-solid absolute left-0 top-full z-30 mt-1 max-h-[22rem] w-[min(22rem,80vw)] overflow-y-auto rounded-card border border-line bg-paper p-1 shadow-lg"
        >
          {surfaces.length === 0 && (
            <p className="px-2 py-2 text-2xs text-ink-muted">Neo isn't using any other browser for you right now.</p>
          )}
          {surfaces.map(s => {
            const shown = s.key === current
            return (
              <button
                key={s.key}
                type="button"
                role="menuitem"
                data-testid="pane-surface"
                data-surface={s.key}
                aria-current={shown || undefined}
                onClick={() => {
                  if (!s.viewable) {
                    setNote(s.note || "This one can't be shown live.")
                    return
                  }
                  setOpen(false)
                  onPick(s)
                }}
                className={clsx(
                  'flex w-full min-w-0 flex-col items-start rounded-card px-2 py-1.5 text-left focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
                  shown ? 'bg-bubble' : 'hover:bg-bubble',
                  !s.viewable && 'opacity-70',
                )}
              >
                <span className="flex w-full min-w-0 items-center gap-1.5 text-xs text-ink">
                  {s.live && <span aria-label="live" className="h-1.5 w-1.5 shrink-0 rounded-full bg-blue" />}
                  <span className="min-w-0 truncate font-medium">{surfaceTitle(s)}</span>
                  {s.popup && (
                    <span className="shrink-0 rounded-pill border border-line px-1 text-[10px] text-ink-muted">popup</span>
                  )}
                  {shown && <span className="ml-auto shrink-0 text-[10px] text-blue">showing</span>}
                </span>
                <span className="w-full truncate text-[11px] text-ink-muted">
                  {surfaceWhere(s)}
                  {s.driver ? ` · ${s.driver}` : ''}
                  {!s.viewable ? ' · no live view' : ''}
                </span>
              </button>
            )
          })}
          {note && (
            <p role="status" className="border-t border-line px-2 py-1.5 text-2xs text-ink-soft">
              {note}
            </p>
          )}
        </div>
      )}
    </div>
  )
}
