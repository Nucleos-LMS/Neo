import { useCallback, useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from 'react'
import { readVisibleArea } from '../lib/visibleArea'
import { createPortal } from 'react-dom'
import { X as XIcon } from '@phosphor-icons/react'
import clsx from 'clsx'
import { Avatar } from './Avatar'
import { ContactChip } from './ContactPopover'
import { personFromName } from '../lib/live'
import { searchContacts, type Contact } from '../lib/api'

/**
 * Reusable pill input for a single email address field (To / Cc / Bcc).
 *
 *  - Each address renders as a removable pill (matches the app's chip styling:
 *    `rounded-pill bg-bubble px-2 py-0.5 text-2xs`). Backspace on an empty
 *    input removes the last pill.
 *  - Typing debounces 200ms then queries GET /api/contacts (prior request is
 *    aborted). Results render in a keyboard-navigable dropdown listbox modelled
 *    on Pill.tsx's Menu chrome.
 *  - A pill is added when a dropdown item is chosen (its email) or the user
 *    free-types a valid email and presses Enter / comma / blur. Invalid free
 *    text is kept in the input with a subtle invalid state and not added.
 *  - Fully controlled: never writes PATCH itself, only calls `onChange`.
 */

const DEBOUNCE_MS = 200
// Pragmatic email shape — good enough to gate free-typed adds; the server is
// the source of truth for what's ultimately sendable.
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/

function isValidEmail(s: string): boolean {
  return EMAIL_RE.test(s.trim())
}

function labelFor(addr: string): string {
  return addr.includes('@') ? addr.split('@')[0] : addr
}

/** DataTransfer mime for dragging a recipient chip between address lines. */
const DRAG_MIME = 'application/x-echo-recipient'

export type ContactPillInputProps = {
  value: string[]
  onChange: (next: string[]) => void
  placeholder?: string
  ariaLabel: string
  /** This line's identity ('to' | 'cc' | 'bcc'). Enables dragging chips OUT
   *  of this line — the payload carries {addr, from}. */
  field?: string
  /** Show the whole address on each pill, not only the part before the "@".
   *  For anything that sends: two people can share a first half. */
  showAddress?: boolean
  /** Called when a chip from ANOTHER line is dropped here — the parent moves
   *  the address between lists (single atomic form update). */
  onMoveIn?: (addr: string, fromField: string) => void
}

export function ContactPillInput({
  value,
  onChange,
  placeholder,
  ariaLabel,
  field,
  showAddress,
  onMoveIn,
}: ContactPillInputProps) {
  const [draft, setDraft] = useState('')
  const [invalid, setInvalid] = useState(false)
  const [results, setResults] = useState<Contact[]>([])
  // True once a query came back with zero matches — drives the
  // 'no matches' hint (silence reads as broken).
  const [searchedEmpty, setSearchedEmpty] = useState(false)
  const [open, setOpen] = useState(false)
  const [active, setActive] = useState(0)
  const [dropHot, setDropHot] = useState(false)

  const rootRef = useRef<HTMLDivElement>(null)
  const listRef = useRef<HTMLDivElement>(null)
  const [menuStyle, setMenuStyle] = useState<CSSProperties | null>(null)
  const debounceRef = useRef<number | undefined>(undefined)
  const abortRef = useRef<AbortController | null>(null)
  const seqRef = useRef(0)

  useEffect(() => {
    return () => {
      if (debounceRef.current) window.clearTimeout(debounceRef.current)
      abortRef.current?.abort()
    }
  }, [])

  const has = useCallback(
    (addr: string) => value.some(v => v.toLowerCase() === addr.trim().toLowerCase()),
    [value],
  )

  const addAddr = useCallback(
    (addr: string): boolean => {
      const v = addr.trim().replace(/,$/, '').trim()
      if (!v || !isValidEmail(v)) return false
      if (!has(v)) onChange([...value, v])
      return true
    },
    [has, onChange, value],
  )

  const removeAddr = useCallback(
    (addr: string) => {
      onChange(value.filter(v => v !== addr))
    },
    [onChange, value],
  )

  const closeMenu = useCallback(() => {
    setOpen(false)
    setResults([])
    setSearchedEmpty(false)
    setActive(0)
  }, [])

  // Debounced typeahead against GET /api/contacts. Aborts the prior request.
  useEffect(() => {
    const q = draft.trim()
    if (debounceRef.current) window.clearTimeout(debounceRef.current)
    if (q.length < 2) {
      abortRef.current?.abort()
      setResults([])
      setSearchedEmpty(false)
      setOpen(false)
      return
    }
    debounceRef.current = window.setTimeout(() => {
      abortRef.current?.abort()
      const ctrl = new AbortController()
      abortRef.current = ctrl
      const seq = ++seqRef.current
      searchContacts(q, ctrl.signal)
        .then(r => {
          if (seq !== seqRef.current) return
          const rows = (r.contacts ?? []).filter(c => !has(c.email))
          setResults(rows)
          setSearchedEmpty(rows.length === 0)
          setActive(0)
          // Open even with zero rows: the menu renders an honest "no
          // matches / type a full email" hint instead of silence.
          setOpen(true)
        })
        .catch(() => {
          if (seq !== seqRef.current) return
          setResults([])
          setSearchedEmpty(false)
          setOpen(false)
        })
    }, DEBOUNCE_MS)
    return () => {
      if (debounceRef.current) window.clearTimeout(debounceRef.current)
    }
  }, [draft, has])

  // Close the dropdown on an outside click.
  useEffect(() => {
    if (!open) return
    function handler(e: MouseEvent) {
      const t = e.target as Node
      if (rootRef.current?.contains(t) || listRef.current?.contains(t)) return
      closeMenu()
    }
    document.addEventListener('mousedown', handler)
    return () => document.removeEventListener('mousedown', handler)
  }, [open, closeMenu])

  // The results list is PORTALLED to <body> with fixed positioning
  // (iPad: in the task header's "+N" participants panel — a
  // HeaderPopover with overflow-hidden — the absolute `top-full` list was
  // clipped to the panel, so typing "Toby" showed nothing at all). Any
  // overflow-hidden / backdrop-filter ancestor did the same. Measure the
  // field and hang the list under it, flipping ABOVE when the on-screen
  // keyboard leaves too little room below (visualViewport, not innerHeight).
  const menuVisible = open && (results.length > 0 || searchedEmpty)
  const placeMenu = useCallback(() => {
    const r = rootRef.current?.getBoundingClientRect()
    if (!r) return
    const area = readVisibleArea()
    const vTop = area.top
    const vBottom = area.bottom
    const vw = window.innerWidth
    const GAP = 6
    const GUTTER = 8
    const below = vBottom - r.bottom - GAP - GUTTER
    const above = r.top - vTop - GAP - GUTTER
    const width = Math.min(Math.max(r.width, 256), 352, vw - GUTTER * 2)
    const left = Math.max(GUTTER, Math.min(r.left, vw - width - GUTTER))
    const up = below < 180 && above > below
    setMenuStyle(
      up
        ? { left, width, bottom: Math.round(document.documentElement.clientHeight - r.top + GAP), maxHeight: Math.max(above, 96) }
        : { left, width, top: Math.round(r.bottom + GAP), maxHeight: Math.max(below, 96) },
    )
  }, [])
  useLayoutEffect(() => {
    if (!menuVisible) { setMenuStyle(null); return }
    placeMenu()
    const vv = window.visualViewport
    window.addEventListener('resize', placeMenu)
    window.addEventListener('scroll', placeMenu, true)
    vv?.addEventListener('resize', placeMenu)
    vv?.addEventListener('scroll', placeMenu)
    return () => {
      window.removeEventListener('resize', placeMenu)
      window.removeEventListener('scroll', placeMenu, true)
      vv?.removeEventListener('resize', placeMenu)
      vv?.removeEventListener('scroll', placeMenu)
    }
  }, [menuVisible, results.length, placeMenu])

  function pick(c: Contact) {
    addAddr(c.email)
    setDraft('')
    setInvalid(false)
    closeMenu()
  }

  function commitDraft(): boolean {
    const v = draft.trim().replace(/,$/, '').trim()
    if (!v) return true
    if (addAddr(v)) {
      setDraft('')
      setInvalid(false)
      closeMenu()
      return true
    }
    setInvalid(true)
    return false
  }

  function onKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    if (open && results.length > 0) {
      if (e.key === 'ArrowDown') {
        e.preventDefault()
        setActive(a => (a + 1) % results.length)
        return
      }
      if (e.key === 'ArrowUp') {
        e.preventDefault()
        setActive(a => (a - 1 + results.length) % results.length)
        return
      }
      if (e.key === 'Enter') {
        e.preventDefault()
        pick(results[active])
        return
      }
      if (e.key === 'Escape') {
        e.preventDefault()
        closeMenu()
        return
      }
    }
    if (e.key === 'Enter' || e.key === ',') {
      e.preventDefault()
      commitDraft()
    } else if (e.key === 'Backspace' && draft === '' && value.length > 0) {
      removeAddr(value[value.length - 1])
    }
  }

  return (
    <div
      ref={rootRef}
      className={clsx(
        'relative flex min-w-0 flex-1 flex-wrap items-center gap-1.5 rounded-card transition-shadow',
        dropHot && 'ring-2 ring-blue/50',
      )}
      // Drop target: accept a recipient chip dragged from another line.
      onDragOver={e => {
        if (onMoveIn && e.dataTransfer.types.includes(DRAG_MIME)) {
          e.preventDefault()
          e.dataTransfer.dropEffect = 'move'
          setDropHot(true)
        }
      }}
      onDragLeave={() => setDropHot(false)}
      onDrop={e => {
        setDropHot(false)
        if (!onMoveIn) return
        const raw = e.dataTransfer.getData(DRAG_MIME)
        if (!raw) return
        e.preventDefault()
        try {
          const d = JSON.parse(raw) as { addr?: string; from?: string }
          if (d.addr && d.from && d.from !== field) onMoveIn(d.addr, d.from)
        } catch {
          /* malformed payload — ignore */
        }
      }}
    >
      {value.map(addr => {
        const label = showAddress ? addr : labelFor(addr)
        const person = personFromName(labelFor(addr), { email: addr, id: `pill_${addr}` })
        return (
          <span
            key={addr}
            draggable={!!field}
            onDragStart={e => {
              if (!field) return
              e.dataTransfer.setData(DRAG_MIME, JSON.stringify({ addr, from: field }))
              e.dataTransfer.setData('text/plain', addr)
              e.dataTransfer.effectAllowed = 'move'
            }}
            className={clsx(
              'inline-flex min-w-0 items-center gap-1.5 rounded-pill bg-bubble px-2 py-0.5 text-2xs font-medium text-ink',
              field && 'cursor-grab active:cursor-grabbing',
            )}
          >
            <ContactChip label={label} email={addr}>
              <span className="inline-flex min-w-0 items-center gap-1.5">
                <Avatar person={person} size="xs" />
                <span title={addr} className={clsx(showAddress && 'min-w-0 break-all')}>{label}</span>
              </span>
            </ContactChip>
            <button
              type="button"
              aria-label={`Remove ${addr}`}
              onClick={() => removeAddr(addr)}
              className="-mr-0.5 rounded-pill p-0.5 text-ink-muted hover:bg-paper/50 hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sage-deep"
            >
              <XIcon size={10} weight="bold" />
            </button>
          </span>
        )
      })}

      <input
        type="text"
        value={draft}
        onChange={e => {
          setDraft(e.target.value)
          if (invalid) setInvalid(false)
        }}
        onKeyDown={onKeyDown}
        onBlur={() => {
          // Delay so a click on a dropdown option resolves before we close.
          window.setTimeout(() => {
            commitDraft()
            closeMenu()
          }, 120)
        }}
        onFocus={() => {
          if (results.length > 0 || searchedEmpty) setOpen(true)
        }}
        placeholder={value.length === 0 ? (placeholder ?? 'Add recipient') : 'Add'}
        aria-label={ariaLabel}
        role="combobox"
        aria-expanded={open}
        aria-autocomplete="list"
        spellCheck={false}
        className={clsx(
          'min-w-[7rem] flex-1 bg-transparent text-2xs text-ink placeholder:text-ink-muted focus:outline-none',
          invalid && 'text-red placeholder:text-red/60',
        )}
      />

      {menuVisible && menuStyle && createPortal(
        <div
          ref={listRef}
          role="listbox"
          style={menuStyle}
          className={clsx(
            // z above HeaderPopover's catcher (99) and panel (100).
            'fixed z-[110] overflow-y-auto',
            'rounded-card border border-line bg-paper p-1 shadow-lift',
            'origin-top-left animate-[pillOpen_var(--duration-base)_var(--ease-humanist)]',
          )}
        >
          {results.length === 0 && (
            <div className="px-2.5 py-2 text-2xs leading-snug text-ink-muted">
              No matches in your directory.{' '}
              {isValidEmail(draft.trim())
                ? 'Press Enter to add this address.'
                : 'Type a full email address to add someone, or connect Microsoft 365 / Slack in Integrations to search your org.'}
            </div>
          )}
          {results.map((c, i) => {
            const person = personFromName(c.name, { email: c.email, id: `opt_${c.email}` })
            return (
              <button
                type="button"
                key={c.email}
                // Use onMouseDown so the pick fires before the input's blur.
                onMouseDown={e => {
                  e.preventDefault()
                  pick(c)
                }}
                onMouseEnter={() => setActive(i)}
                role="option"
                aria-selected={i === active}
                className={clsx(
                  'flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left text-sm',
                  'hover:bg-bubble focus:bg-bubble focus:outline-none',
                  i === active && 'bg-bubble',
                )}
              >
                <Avatar person={person} size="sm" />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-ink">{c.name}</span>
                  <span className="block truncate text-xs text-ink-muted">{c.email}</span>
                </span>
              </button>
            )
          })}
        </div>,
        document.body,
      )}
    </div>
  )
}
