import { useEffect, useRef, useState } from 'react'
import {
  ArrowSquareOut,
  CheckCircle,
  CircleNotch,
  Cloud,
  Copy,
  EnvelopeSimple,
  GoogleLogo,
  LinkedinLogo,
  MicrosoftOutlookLogo,
  Plug,
  SlackLogo,
  SquaresFour,
} from '@phosphor-icons/react'
import { Avatar } from './Avatar'
import { personFromName } from '../lib/live'
import {
  fetchContactSources,
  lookupContact,
  type ContactLookup,
  type ContactSource,
} from '../lib/api'

/**
 * Unified contact card. Tapping any contact pill (draft To/Cc, participants
 * row, message senders) opens a card with the person's name + address, then
 * LAZILY resolves them against every connected data source — Office 365,
 * Google, HubSpot, Salesforce, Slack, ClickUp, LinkedIn — one request per
 * source, each row rendering the moment its lookup lands. A slow or broken
 * source never blocks the rest of the card.
 */

const SOURCE_ICON: Record<string, React.ComponentType<{ size?: number; className?: string }>> = {
  office365: MicrosoftOutlookLogo,
  google: GoogleLogo,
  slack: SlackLogo,
  linkedin: LinkedinLogo,
  salesforce: Cloud,
  clickup: SquaresFour,
}

type RowState =
  | { kind: 'loading' }
  | { kind: 'done'; result: ContactLookup }
  | { kind: 'failed' }

function profileLine(result: ContactLookup): string {
  const p = result.profile ?? {}
  const parts: string[] = []
  if (p.title) parts.push(p.title)
  if (p.company) parts.push(p.company)
  if (parts.length === 0 && p.note) parts.push(p.note)
  if (parts.length === 0 && p.last_subject) parts.push(`Last: ${p.last_subject}`)
  if (parts.length === 0 && p.handle) parts.push(p.handle)
  if (parts.length === 0 && p.name) parts.push(p.name)
  return parts.join(' · ')
}

function SourceRow({ source, state }: { source: ContactSource; state: RowState }) {
  const Icon = SOURCE_ICON[source.slug] ?? Plug
  const base = 'flex items-center gap-2 py-1 text-xs'

  if (state.kind === 'loading' || (state.kind === 'done' && state.result.status === 'pending')) {
    return (
      <span className={`${base} text-ink-muted`}>
        <Icon size={14} className="shrink-0" />
        <span className="truncate">{source.label}</span>
        <CircleNotch size={12} className="ml-auto shrink-0 animate-spin" />
      </span>
    )
  }
  if (state.kind === 'failed') {
    return (
      <span className={`${base} text-ink-muted`}>
        <Icon size={14} className="shrink-0" />
        <span className="truncate">{source.label}</span>
        <span className="ml-auto shrink-0 text-2xs">unavailable</span>
      </span>
    )
  }

  const r = state.result
  if (r.status === 'disconnected') return null
  if (r.status === 'none' || r.status === 'error') {
    return (
      <span className={`${base} text-ink-muted`}>
        <Icon size={14} className="shrink-0" />
        <span className="truncate">{source.label}</span>
        <span className="ml-auto shrink-0 text-2xs">
          {r.status === 'error' ? 'error' : 'no match'}
        </span>
      </span>
    )
  }

  const line = profileLine(r)
  const inner = (
    <>
      <Icon size={14} className="shrink-0 text-ink-soft" />
      <span className="min-w-0">
        <span className="block truncate font-medium text-ink">{source.label}</span>
        {line && <span className="block truncate text-2xs text-ink-soft">{line}</span>}
      </span>
      {r.url && <ArrowSquareOut size={12} className="ml-auto shrink-0 text-ink-muted" />}
    </>
  )
  if (r.url) {
    return (
      <a
        href={r.url}
        target="_blank"
        rel="noreferrer noopener"
        className={`${base} -mx-1.5 rounded px-1.5 no-underline transition-colors hover:bg-surface`}
      >
        {inner}
      </a>
    )
  }
  return <span className={base}>{inner}</span>
}

function SourceProfiles({ email, name }: { email: string; name: string }) {
  const [sources, setSources] = useState<ContactSource[] | null>(null)
  const [sourcesFailed, setSourcesFailed] = useState(false)
  const [rows, setRows] = useState<Record<string, RowState>>({})

  useEffect(() => {
    let alive = true
    fetchContactSources()
      .then(all => {
        if (!alive) return
        const usable = all.filter(s => s.connected)
        setSources(usable)
        setRows(Object.fromEntries(usable.map(s => [s.slug, { kind: 'loading' as const }])))
        // Lazy per source: independent requests, each row lands on its own.
        for (const s of usable) {
          lookupContact(s.slug, email, name)
            .then(result => {
              if (alive) setRows(prev => ({ ...prev, [s.slug]: { kind: 'done', result } }))
              // The fast answer skipped a headless browser (Salesforce /
              // LinkedIn): fetch the resolved row now, after first paint.
              // A failed deep call keeps the fast row (e.g. the search link).
              if (!result.deferred) return
              lookupContact(s.slug, email, name, { deep: true })
                .then(deepResult => {
                  if (alive) setRows(prev => ({ ...prev, [s.slug]: { kind: 'done', result: deepResult } }))
                })
                .catch(() => {
                  if (alive && result.status === 'pending')
                    setRows(prev => ({ ...prev, [s.slug]: { kind: 'failed' } }))
                })
            })
            .catch(() => {
              if (alive) setRows(prev => ({ ...prev, [s.slug]: { kind: 'failed' } }))
            })
        }
      })
      .catch(() => {
        if (alive) setSourcesFailed(true)
      })
    return () => {
      alive = false
    }
  }, [email, name])

  if (sourcesFailed) return null
  if (!sources) {
    return (
      <span className="mt-2 flex items-center gap-1.5 border-t border-line pt-2 text-2xs text-ink-muted">
        <CircleNotch size={11} className="animate-spin" /> Checking connected profiles…
      </span>
    )
  }
  if (sources.length === 0) return null

  return (
    <span className="mt-2 block border-t border-line pt-1.5">
      <span className="block text-2xs font-semibold uppercase tracking-wide text-ink-muted">
        Profiles
      </span>
      <span className="block max-h-48 overflow-y-auto">
        {sources.map(s => (
          <SourceRow key={s.slug} source={s} state={rows[s.slug] ?? { kind: 'loading' }} />
        ))}
      </span>
    </span>
  )
}

export function ContactChip({
  label,
  email,
  children,
}: {
  label: string
  /** Omit when unknown (e.g. a participant bubble that only has a display
   *  name) — the card still opens and resolves sources by name. */
  email?: string
  children: React.ReactNode
}) {
  const addr = email ?? ''
  const [open, setOpen] = useState(false)
  const [copied, setCopied] = useState(false)
  // Anchor side: a chip near the right viewport edge (e.g. the owner pill in
  // the header) would push a left-anchored popover off-screen.
  const [alignRight, setAlignRight] = useState(false)
  const wrapRef = useRef<HTMLSpanElement | null>(null)

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent | TouchEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('touchstart', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('touchstart', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  const person = personFromName(label, { email: addr, id: `cp_${addr || label}` })

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(addr)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1400)
    } catch {
      /* clipboard unavailable (http/permissions) — the address is visible */
    }
  }

  return (
    <span ref={wrapRef} className="relative inline-flex">
      <button
        type="button"
        onClick={() => {
          const r = wrapRef.current?.getBoundingClientRect()
          if (r) setAlignRight(r.left > window.innerWidth / 2)
          setOpen(o => !o)
        }}
        aria-expanded={open}
        aria-label={`Contact details for ${label}`}
        className="inline-flex min-w-0 cursor-pointer border-0 bg-transparent p-0 text-left"
      >
        {children}
      </button>
      {open && (
        <span
          className={`absolute top-full z-50 mt-1.5 block w-72 max-w-[min(19rem,calc(100vw-2rem))] rounded-card border border-line bg-paper px-3 py-2.5 shadow-lift ${
            alignRight ? 'right-0' : 'left-0'
          }`}
        >
          <span className="flex items-start gap-2.5">
            <Avatar person={person} size="sm" />
            <span className="min-w-0 flex-1">
              <span className="block truncate text-[13px] font-semibold text-ink">{label}</span>
              {addr && (
                <span className="mt-0.5 flex items-center gap-1.5">
                  <EnvelopeSimple size={12} className="shrink-0 text-ink-muted" />
                  <span className="select-all break-all text-xs text-ink-soft">{addr}</span>
                </span>
              )}
              {addr && (
                <button
                  type="button"
                  onClick={copy}
                  className="mt-1.5 inline-flex items-center gap-1 rounded-pill border border-line px-2 py-0.5 text-2xs font-medium text-ink-soft transition-colors hover:text-ink"
                >
                  {copied ? (
                    <>
                      <CheckCircle size={11} weight="fill" className="text-green" /> Copied
                    </>
                  ) : (
                    <>
                      <Copy size={11} /> Copy address
                    </>
                  )}
                </button>
              )}
            </span>
          </span>
          <SourceProfiles email={addr} name={label} />
        </span>
      )}
    </span>
  )
}
