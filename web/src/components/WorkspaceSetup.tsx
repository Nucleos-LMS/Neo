import { useEffect, useState } from 'react'
import clsx from 'clsx'
import { CaretDown, CheckCircle } from '@phosphor-icons/react'
import { AppSetupForm } from './AppSetupForm'
import {
  getSetupStatus, type SetupRow, type SetupSaveResult, type SetupStatus,
} from '../lib/api'

/**
 * Workspace setup — the ORG half of a connection, in the app.
 *
 * An integration needs its OAuth client (or API key) on disk before ANYONE
 * can press Connect. That wizard used to live ONLY on the legacy Jinja
 * /integrations page, so an in-app Connect on an unconfigured integration
 * threw the user out of the SPA into a different-looking page (the owner:
 * "all css dies?"). Same server endpoints (/api/setup/*), now
 * rendered in the app's own chrome.
 *
 * Secrets discipline is unchanged: values POST straight to the server, which
 * writes them 0600 to the credentials dir and echoes back only a filename.
 * Nothing is stored in the browser, and nothing enters a chat thread.
 *
 * Super-admin only — the endpoints re-check server-side; a 403 just renders
 * the section empty for everyone else.
 */

function SetupItem({ row, origin, onSaved, focused }: {
  row: SetupRow
  origin: string
  onSaved: () => void
  focused?: boolean
}) {
  const [open, setOpen] = useState(!!focused)
  const [done, setDone] = useState<SetupSaveResult | null>(null)
  const ready = done ? (done.ready ?? done.ok) : (row.ready ?? row.configured)

  return (
    <li className="rounded-2xl border border-line bg-surface px-4 py-3 shadow-soft">
      <button
        type="button"
        onClick={() => setOpen(o => !o)}
        className="flex w-full items-center justify-between gap-3 text-left"
      >
        <span className="flex min-w-0 items-center gap-2">
          <span className="truncate text-sm font-semibold text-ink">{row.display_name}</span>
          {row.identity_mode && (
            // Plain words, not jargon: this says WHOSE account Neo uses, which
            // is the only thing the reader needs.
            <span className="rounded-pill border border-line px-1.5 py-0.5 text-[9px] font-medium text-ink-muted">
              {row.identity_mode === 'personal'
                ? 'each person signs in'
                : row.identity_mode === 'split'
                  ? 'org app · each person signs in'
                  : 'one shared org account'}
            </span>
          )}
        </span>
        <span className="flex shrink-0 items-center gap-2">
          {ready ? (
            <span className="inline-flex items-center gap-1 text-2xs font-medium text-green">
              <CheckCircle size={12} weight="fill" /> configured
            </span>
          ) : (
            <span className="text-2xs text-amber">not configured</span>
          )}
          <CaretDown
            size={12}
            weight="bold"
            className={clsx('text-ink-muted transition-transform', open && 'rotate-180')}
          />
        </span>
      </button>

      {open && (
        <div className="mt-3 space-y-3 border-t border-line pt-3">
          <AppSetupForm
            row={row} origin={origin} replacing={row.ready ?? row.configured}
            onSaved={r => { setDone(r); onSaved() }}
          />
          {done && (
            <p role="status" className="text-[12px] leading-snug text-green">
              Saved.{done.next ? ` ${done.next}` : ''}
            </p>
          )}
        </div>
      )}
    </li>
  )
}

export function WorkspaceSetup({ focusSlug }: { focusSlug?: string | null }) {
  const [data, setData] = useState<SetupStatus | null>(null)
  const [showAll, setShowAll] = useState(false)
  const [reload, setReload] = useState(0)
  // COLLAPSED BY DEFAULT ("the connecting apps page is a
  // mess"). This is the ADMIN surface — twelve org-credential forms — and it
  // was sitting above every app card, so the first thing anyone opening
  // Connections read was a config console for somebody else's job. It opens
  // on its own when a Connect actually bounced someone here (?setup=<slug>).
  // null = the reader hasn't touched it, so a ?setup=<slug> bounce decides.
  const [panelOpen, setPanelOpen] = useState<boolean | null>(null)
  const openPanel = panelOpen ?? !!focusSlug

  useEffect(() => {
    const ctrl = new AbortController()
    getSetupStatus(ctrl.signal).then(setData).catch(() => setData(null))
    return () => ctrl.abort()
  }, [reload])

  // The section sits below the connection cards, so a Connect that lands
  // here has to bring the reader with it.
  useEffect(() => {
    if (!data || !focusSlug) return
    document.getElementById('setup-wizard')?.scrollIntoView({ block: 'start' })
  }, [data, focusSlug])

  if (!data) return null // not a super-admin (403) or not loaded yet
  const withRecipe = data.rows.filter(r => r.has_recipe)
  const pending = withRecipe.filter(r => !(r.ready ?? r.configured))
  // Arriving from a Connect on an unconfigured integration (the OAuth start
  // route bounces here with ?setup=<slug>): show THAT one even if it is
  // already configured and the list is collapsed to pending-only, so the
  // reader never lands on a section that doesn't mention what they clicked.
  const shown = showAll
    ? withRecipe
    : [...pending, ...withRecipe.filter(r => r.slug === focusSlug && (r.ready ?? r.configured))]
  if (withRecipe.length === 0) return null

  return (
    <section id="setup-wizard" className="mb-6 scroll-mt-20">
      <button
        type="button"
        onClick={() => setPanelOpen(o => !(o ?? !!focusSlug))}
        aria-expanded={openPanel}
        className="flex w-full items-center gap-2 rounded-2xl border border-line bg-surface px-4 py-2.5 text-left transition hover:bg-bubble"
      >
        <CaretDown
          size={11}
          weight="bold"
          className={clsx('shrink-0 text-ink-muted transition-transform', openPanel && 'rotate-180')}
        />
        <span className="flex-1 text-[13px] font-medium text-ink">Workspace setup</span>
        <span className="text-2xs text-ink-muted">
          super-admin · {pending.length} to configure
        </span>
      </button>
      {!openPanel ? null : (
      <div className="mt-2">
      <header className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="sr-only">Workspace setup</h2>
        <span className="text-2xs text-ink-muted">
          super-admin only · {pending.length} to configure
          {withRecipe.length > pending.length && (
            <>
              {' · '}
              <button
                type="button"
                onClick={() => setShowAll(s => !s)}
                className="underline decoration-line underline-offset-2 hover:text-ink"
              >
                {showAll ? 'hide configured' : 'show all'}
              </button>
            </>
          )}
        </span>
      </header>
      <p className="mb-2 text-2xs leading-relaxed text-ink-muted">
        The org-level half of a connection: an integration needs its OAuth
        client (or API key) here before anyone can press Connect.
      </p>
      <ul className="space-y-2">
        {shown.map(r => (
          <SetupItem
            key={r.slug}
            row={r}
            origin={data.origin}
            focused={r.slug === focusSlug}
            onSaved={() => setReload(n => n + 1)}
          />
        ))}
      </ul>
      </div>
      )}
    </section>
  )
}
