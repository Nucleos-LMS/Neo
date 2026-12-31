import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { MagnifyingGlass, X } from '@phosphor-icons/react'
import clsx from 'clsx'
import { hitHref, searchSettings, type SettingHit } from './settingEntries'

/**
 * The Settings search box. Type, pick a result (click or
 * ↑/↓ + Enter), and the setting's pane opens scrolled to it. `/` focuses it
 * from anywhere on a Settings page.
 */
export function SettingsSearch({ isAdmin, publisher, className }: {
  isAdmin: boolean
  publisher: boolean
  className?: string
}) {
  const navigate = useNavigate()
  const [q, setQ] = useState('')
  const [open, setOpen] = useState(false)
  const [sel, setSel] = useState(0)
  const inputRef = useRef<HTMLInputElement>(null)
  const listId = useId()
  const hits = useMemo(() => searchSettings(q, { isAdmin, publisher }), [q, isAdmin, publisher])

  useEffect(() => { setSel(0) }, [q])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== '/' || e.metaKey || e.ctrlKey || e.altKey) return
      const t = e.target as HTMLElement | null
      if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return
      // Only the visible box (rail on desktop, menu on a phone) takes it.
      if (!inputRef.current || inputRef.current.offsetParent === null) return
      e.preventDefault()
      inputRef.current.focus()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const go = (h: SettingHit) => {
    navigate(hitHref(h))
    setQ('')
    setOpen(false)
    inputRef.current?.blur()
  }

  const showList = open && q.trim().length > 0

  return (
    <div className={clsx('relative', className)}>
      <div className="flex items-center gap-2 rounded-card border border-line bg-paper px-2.5 py-1.5 focus-within:border-ink">
        <MagnifyingGlass size={14} weight="bold" className="shrink-0 text-ink-muted" />
        <input
          ref={inputRef}
          type="search"
          value={q}
          onChange={e => { setQ(e.target.value); setOpen(true) }}
          onFocus={() => setOpen(true)}
          // Delay so a click on a result lands before the list unmounts.
          onBlur={() => setTimeout(() => setOpen(false), 150)}
          onKeyDown={e => {
            if (e.key === 'ArrowDown') { e.preventDefault(); setSel(s => Math.min(s + 1, hits.length - 1)) }
            else if (e.key === 'ArrowUp') { e.preventDefault(); setSel(s => Math.max(s - 1, 0)) }
            else if (e.key === 'Enter' && hits[sel]) { e.preventDefault(); go(hits[sel]) }
            else if (e.key === 'Escape') { setQ(''); setOpen(false); inputRef.current?.blur() }
          }}
          placeholder="Search settings"
          aria-label="Search settings"
          role="combobox"
          aria-expanded={showList}
          aria-controls={listId}
          aria-autocomplete="list"
          aria-activedescendant={showList && hits[sel] ? `${listId}-${sel}` : undefined}
          className="min-w-0 flex-1 bg-transparent text-[13px] text-ink outline-none placeholder:text-ink-muted [&::-webkit-search-cancel-button]:hidden"
        />
        {q ? (
          <button
            type="button"
            aria-label="Clear search"
            onMouseDown={e => e.preventDefault()}
            onClick={() => { setQ(''); inputRef.current?.focus() }}
            className="shrink-0 text-ink-muted hover:text-ink"
          >
            <X size={12} weight="bold" />
          </button>
        ) : (
          <kbd className="hidden shrink-0 rounded border border-line px-1 text-[10px] text-ink-muted md:inline">/</kbd>
        )}
      </div>

      {showList && (
        <ul
          id={listId}
          role="listbox"
          aria-label="Matching settings"
          className="absolute left-0 right-0 z-30 mt-1 max-h-[22rem] overflow-y-auto rounded-card border border-line bg-paper py-1 shadow-lg md:w-[20rem]"
        >
          {hits.length === 0 ? (
            <li className="px-3 py-2 text-[13px] text-ink-muted">No settings match “{q.trim()}”</li>
          ) : hits.map((h, i) => (
            <li
              key={`${h.pane}:${h.title}`}
              id={`${listId}-${i}`}
              role="option"
              aria-selected={i === sel}
              onMouseDown={e => e.preventDefault()}
              onMouseEnter={() => setSel(i)}
              onClick={() => go(h)}
              className={clsx('cursor-pointer px-3 py-2', i === sel && 'bg-canvas')}
            >
              <span className="flex items-baseline justify-between gap-2">
                <span className="truncate text-[13px] font-medium text-ink">{h.title}</span>
                <span className="shrink-0 text-2xs text-ink-muted">{h.paneLabel}</span>
              </span>
              {h.desc && <span className="block truncate text-2xs text-ink-muted">{h.desc}</span>}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
