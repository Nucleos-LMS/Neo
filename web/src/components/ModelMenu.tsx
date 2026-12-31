import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { CaretDown, CaretRight } from '@phosphor-icons/react'
import clsx from 'clsx'
import type { ModelOption } from '../lib/api'
import { usableBottom } from '../lib/visibleArea'
import { foldDefaultRow } from '../lib/modelRows'

/** The rows of a model menu: the current models, then every older one folded
 *  under "More models". The section starts closed unless the picked model is
 *  inside it, so the selected row is always on screen. */
export function ModelRows({ options, value, onPick }: {
  options: ModelOption[]
  value: string
  onPick: (id: string) => void
}) {
  const { rows, selected } = foldDefaultRow(options, value)
  const current = rows.filter(o => !o.legacy)
  const legacy = rows.filter(o => o.legacy)
  const [more, setMore] = useState(() => legacy.some(o => o.id === selected))
  const row = (o: ModelOption) => {
    const active = o.id === selected
    return (
      <button
        key={o.id || 'default'}
        type="button"
        role="menuitemradio"
        aria-checked={active}
        onClick={() => onPick(o.id)}
        className={clsx(
          'flex w-full items-start gap-2 px-3 py-2 text-left hover:bg-bubble',
          active && 'bg-bubble/60',
        )}
      >
        <span className={clsx('mt-1 h-1.5 w-1.5 shrink-0 rounded-full', active ? 'bg-echo' : 'bg-transparent')} />
        <span className="min-w-0">
          <span className="flex items-center gap-1.5">
            <span className="truncate text-[13px] font-medium text-ink">{o.label}</span>
            {/* Non-Anthropic rows only: Neo owns the Claude path, so
                anything else is the newer, less-proven integration. */}
            {o.provider && o.provider !== 'anthropic' && (
              <span className="shrink-0 rounded-pill bg-amber/15 px-1.5 py-0.5 text-[9px] font-semibold uppercase tracking-wide text-amber-deep">
                Experimental
              </span>
            )}
          </span>
          {o.sub && <span className="block text-[11px] text-ink-muted">{o.sub}</span>}
        </span>
      </button>
    )
  }
  return (
    <>
      {current.map(row)}
      {legacy.length > 0 && (
        <>
          <button
            type="button"
            aria-expanded={more}
            onClick={() => setMore(m => !m)}
            className="flex w-full items-center gap-1.5 border-t border-line px-3 py-2 text-left text-[12px] font-medium text-ink-muted hover:bg-bubble hover:text-ink"
          >
            {more ? <CaretDown size={10} weight="bold" /> : <CaretRight size={10} weight="bold" />}
            More models
          </button>
          {more && legacy.map(row)}
        </>
      )}
    </>
  )
}

/** A select-shaped button that opens ModelRows. A native <select> cannot
 *  collapse an optgroup, which is why the Settings pickers use this. */
export function ModelSelect({ options, value, onChange, disabled, ariaLabel, className }: {
  options: ModelOption[]
  value: string
  onChange: (id: string) => void
  disabled?: boolean
  ariaLabel: string
  className?: string
}) {
  const [open, setOpen] = useState(false)
  const [pos, setPos] = useState<{ right: number; top?: number; bottom?: number; max: number } | null>(null)
  const btnRef = useRef<HTMLButtonElement>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  // An id outside the list still reads as itself, never as the first row.
  const label = options.find(o => o.id === value)?.label ?? value

  const toggle = () => {
    const b = btnRef.current?.getBoundingClientRect()
    if (!open && b) {
      const below = usableBottom() - b.bottom - 12
      const above = b.top - 12
      const right = Math.max(8, window.innerWidth - b.right)
      // Room for the closed list, or the bigger side.
      setPos(below >= 320 || below >= above
        ? { right, top: b.bottom + 4, max: below }
        : { right, bottom: window.innerHeight - b.top + 4, max: above })
    }
    setOpen(o => !o)
  }
  const close = (refocus = false) => {
    setOpen(false)
    if (refocus) btnRef.current?.focus()
  }

  useLayoutEffect(() => {
    if (!open) return
    const m = menuRef.current
    const el = m?.querySelector<HTMLElement>('[aria-checked="true"]') ?? m?.querySelector<HTMLElement>('button')
    el?.focus()
  }, [open])
  useEffect(() => {
    if (!open) return
    const inside = (t: EventTarget | null) => t instanceof Node
      && (menuRef.current?.contains(t) || btnRef.current?.contains(t))
    const onDown = (e: MouseEvent) => { if (!inside(e.target)) setOpen(false) }
    const onMove = (e: Event) => { if (!inside(e.target)) setOpen(false) }
    document.addEventListener('mousedown', onDown)
    window.addEventListener('resize', onMove)
    window.addEventListener('scroll', onMove, true)
    return () => {
      document.removeEventListener('mousedown', onDown)
      window.removeEventListener('resize', onMove)
      window.removeEventListener('scroll', onMove, true)
    }
  }, [open])

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(true); return }
    if (e.key === 'Tab') { close(true); return }
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return
    e.preventDefault()
    const items = [...(menuRef.current?.querySelectorAll<HTMLElement>('button') ?? [])]
    const at = items.indexOf(document.activeElement as HTMLElement)
    items[(at + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length]?.focus()
  }

  return (
    <>
      <button
        ref={btnRef}
        type="button"
        aria-label={`${ariaLabel}: ${label}`}
        aria-haspopup="menu"
        aria-expanded={open}
        disabled={disabled}
        onClick={toggle}
        className={clsx(
          'inline-flex items-center justify-between gap-2 rounded-lg border border-line bg-paper px-2 py-1.5 text-left text-[13px] text-ink disabled:opacity-60',
          className,
        )}
      >
        <span className="truncate">{label}</span>
        <CaretDown size={10} weight="bold" className="shrink-0 opacity-60" />
      </button>
      {open && pos && createPortal(
        <div
          ref={menuRef}
          role="menu"
          aria-label={ariaLabel}
          onKeyDown={onKeyDown}
          className="fixed z-[100] w-60 overflow-y-auto overscroll-contain rounded-card border border-line bg-paper shadow-lift"
          style={{ right: pos.right, top: pos.top, bottom: pos.bottom, maxHeight: pos.max }}
        >
          <ModelRows
            options={options}
            value={value}
            onPick={id => { close(true); if (id !== value) onChange(id) }}
          />
        </div>,
        document.body,
      )}
    </>
  )
}
