import { useEffect, useState, type FormEvent } from 'react'
import { forgetLogin } from '../lib/loginHint'
import { Link } from 'react-router-dom'
import { SignOut, Gear, UserPlus, Check, X, Plus } from '@phosphor-icons/react'
import clsx from 'clsx'
import { NeoIcon } from './NeoIcon'
import { getMe, switchAccount, logoutOne, type Me } from '../lib/api'
import { ThemeToggle } from './ThemeToggle'
import { clearPaintCache } from '../lib/paintCache'
import { HeaderPopover, usePopoverAnchor } from './HeaderPopover'
import {
  addWorkspace, listWorkspaces, rememberCurrent, removeWorkspace, workspaceHref, type Workspace,
} from '../lib/workspaces'

/**
 * The Neo mark in the top-left of every page header, doubling as the
 * account menu. Click it → a small popover shows who's signed in and a
 * "Sign out" action. Logout is the backend /logout route (session.clear →
 * /login), so it's a real navigation, not a fetch.
 */
export function AccountMenu({ iconSize = 24 }: { iconSize?: number }) {
  const [open, setOpen] = useState(false)
  const [me, setMe] = useState<Me | null>(null)
  const { btnRef, rect } = usePopoverAnchor(open)
  const [workspaces, setWorkspaces] = useState<Workspace[]>(() => listWorkspaces())
  const [adding, setAdding] = useState(false)
  const [draft, setDraft] = useState('')
  const [addError, setAddError] = useState('')
  const here = typeof window !== 'undefined' ? window.location.origin : ''

  useEffect(() => {
    let live = true
    getMe()
      .then(m => {
        if (!live) return
        setMe(m)
        // This workspace always appears in the switcher, labelled with the
        // org's name and the address signed in here.
        const label = (m?.org?.org_name || '').trim() || (here ? new URL(here).host : '')
        if (here) rememberCurrent(here, label, m?.email)
        setWorkspaces(listWorkspaces())
      })
      .catch(() => {
        /* identity is best-effort — the menu still offers Sign out */
      })
    return () => {
      live = false
    }
  }, [])

  return (
    <div className="shrink-0">
      <button
        ref={btnRef}
        type="button"
        onClick={() => setOpen(o => !o)}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label="Account menu"
        className="flex h-9 w-9 items-center justify-center rounded-pill text-ink transition hover:bg-bubble focus:outline-none focus-visible:ring-2 focus-visible:ring-echo sm:h-7 sm:w-7"
      >
        <NeoIcon size={iconSize} />
      </button>

      <HeaderPopover
        open={open}
        rect={rect}
        onClose={() => setOpen(false)}
        fill={false}
        role="menu"
        label="Account menu"
        className="w-60"
      >
        <div className="border-b border-line px-3.5 py-3">
          <p className="mb-1.5 text-2xs uppercase tracking-wide text-ink-muted">Accounts</p>
          {(me?.accounts?.length ? me.accounts : me ? [{ email: me.email, name: me.name }] : []).map(a => {
            const active = a.email.toLowerCase() === (me?.email || '').toLowerCase()
            return (
              <div key={a.email} className="group flex items-center gap-2 rounded-card px-1 py-1">
                <button
                  type="button"
                  disabled={active}
                  onClick={async () => {
                    // Switch, then hard-reload with per-user caches cleared —
                    // on a shared device the outgoing account's rendered data
                    // must never flash for the incoming one.
                    try {
                      await switchAccount(a.email)
                      try { sessionStorage.clear() } catch { /* ok */ }
                      window.location.href = '/app/'
                    } catch { /* stay put */ }
                  }}
                  className={clsx(
                    'flex min-w-0 flex-1 items-center gap-2 text-left',
                    active ? 'cursor-default' : 'hover:opacity-80',
                  )}
                >
                  <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-pill bg-bubble text-2xs font-semibold uppercase text-ink-soft">
                    {(a.name || a.email)[0]}
                  </span>
                  <span className="min-w-0">
                    <span className="block truncate text-[13px] font-medium text-ink">{a.name || a.email.split('@')[0]}</span>
                    <span className="block truncate text-[11px] text-ink-muted">{a.email}</span>
                  </span>
                  {active && <Check size={13} weight="bold" className="ml-auto shrink-0 text-green" />}
                </button>
                {!active && (
                  <button
                    type="button"
                    aria-label={`Sign out ${a.email}`}
                    title="Sign out this account"
                    onClick={async () => {
                      try {
                        await logoutOne(a.email)
                        const m = await getMe().catch(() => null)
                        setMe(m)
                      } catch { /* ignore */ }
                    }}
                    className="shrink-0 rounded-pill p-1 text-ink-muted opacity-0 transition hover:text-red group-hover:opacity-100"
                  >
                    <X size={11} weight="bold" />
                  </button>
                )}
              </div>
            )
          })}
          <a
            href="/login"
            className="mt-1 flex items-center gap-2 rounded-card px-1 py-1.5 text-[13px] font-medium text-blue transition hover:opacity-80"
          >
            <UserPlus size={15} weight="bold" />
            Add account
          </a>
        </div>

        {/* Workspaces: every Neo this device knows, this org's and
            other instances that invited you. Each one signs you in on its own;
            the list only holds addresses, never a session. */}
        <div className="border-b border-line px-3.5 py-3">
          <p className="mb-1.5 text-2xs uppercase tracking-wide text-ink-muted">Workspaces</p>
          {(workspaces.some(w => w.origin === here) || !here
            ? workspaces
            : [{ origin: here, label: new URL(here).host }, ...workspaces]
          ).map(w => {
            const current = w.origin === here
            const host = new URL(w.origin).host
            const body = (
              <>
                <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] bg-bubble text-2xs font-semibold uppercase text-ink-soft">
                  {(w.label || host)[0]}
                </span>
                <span className="min-w-0">
                  <span className="block truncate text-[13px] font-medium text-ink">{w.label || host}</span>
                  <span className="block truncate text-[11px] text-ink-muted">
                    {w.label && w.label !== host ? host : (w.email || 'Signs in when you open it')}
                  </span>
                </span>
                {current && <Check size={13} weight="bold" className="ml-auto shrink-0 text-green" />}
              </>
            )
            return (
              <div key={w.origin} className="group flex items-center gap-2 rounded-card px-1 py-1" data-workspace={w.origin}>
                {current ? (
                  <div className="flex min-w-0 flex-1 items-center gap-2" aria-current="true">{body}</div>
                ) : (
                  <a
                    href={workspaceHref(w)}
                    role="menuitem"
                    className="flex min-w-0 flex-1 items-center gap-2 text-left hover:opacity-80"
                  >
                    {body}
                  </a>
                )}
                {!current && (
                  <button
                    type="button"
                    aria-label={`Remove ${host} from this list`}
                    title="Remove from this list"
                    onClick={() => {
                      removeWorkspace(w.origin)
                      setWorkspaces(listWorkspaces())
                    }}
                    className="shrink-0 rounded-pill p-1 text-ink-muted opacity-0 transition hover:text-red focus:opacity-100 group-hover:opacity-100"
                  >
                    <X size={11} weight="bold" />
                  </button>
                )}
              </div>
            )
          })}
          {adding ? (
            <form
              className="mt-1.5"
              onSubmit={(e: FormEvent) => {
                e.preventDefault()
                const saved = addWorkspace(draft)
                if (!saved) {
                  setAddError('Enter a Neo address like neo.example.com')
                  return
                }
                setWorkspaces(listWorkspaces())
                setDraft('')
                setAddError('')
                setAdding(false)
              }}
            >
              <label className="sr-only" htmlFor="add-workspace-url">Workspace address</label>
              <input
                id="add-workspace-url"
                autoFocus
                value={draft}
                onChange={e => { setDraft(e.target.value); setAddError('') }}
                placeholder="neo.yourcompany.com"
                inputMode="url"
                autoCapitalize="off"
                autoCorrect="off"
                spellCheck={false}
                className="w-full rounded-card border border-line bg-surface px-2 py-1.5 text-[16px] text-ink sm:text-[13px]"
              />
              {addError && <p role="alert" className="mt-1 text-[11px] text-red">{addError}</p>}
              <div className="mt-1.5 flex gap-2">
                <button type="submit" className="rounded-pill bg-blue px-3 py-1 text-[12px] font-medium text-on-blue">Add</button>
                <button
                  type="button"
                  onClick={() => { setAdding(false); setDraft(''); setAddError('') }}
                  className="rounded-pill px-3 py-1 text-[12px] font-medium text-ink-muted hover:text-ink"
                >
                  Cancel
                </button>
              </div>
            </form>
          ) : (
            <button
              type="button"
              onClick={() => setAdding(true)}
              className="mt-1 flex items-center gap-2 rounded-card px-1 py-1.5 text-[13px] font-medium text-blue transition hover:opacity-80"
            >
              <Plus size={15} weight="bold" />
              Add a workspace
            </button>
          )}
        </div>

        {/* Appearance: Light / Dark / System (System follows the OS). */}
        <div className="border-b border-line px-3.5 py-3">
          <p className="mb-2 text-2xs uppercase tracking-wide text-ink-muted">Appearance</p>
          <ThemeToggle />
        </div>

        <Link
          role="menuitem"
          to="/settings"
          onClick={() => setOpen(false)}
          className="flex items-center gap-2.5 border-b border-line px-3.5 py-3 text-[14px] font-medium text-ink transition hover:bg-bubble"
        >
          <Gear size={17} weight="bold" className="text-ink-muted" />
          Settings
        </Link>

        <a
          role="menuitem"
          href="/logout"
          onClick={() => { try { sessionStorage.clear() } catch { /* ok */ } clearPaintCache(); forgetLogin() }}
          className="flex items-center gap-2.5 px-3.5 py-3 text-[14px] font-medium text-ink transition hover:bg-bubble"
        >
          <SignOut size={17} weight="bold" className="text-ink-muted" />
          Sign out{(me?.accounts?.length ?? 0) > 1 ? ' of all accounts' : ''}
        </a>
      </HeaderPopover>
    </div>
  )
}
