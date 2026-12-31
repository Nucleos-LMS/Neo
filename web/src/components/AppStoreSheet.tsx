import { useEffect, useMemo, useRef, useState } from 'react'
import { ArrowLeft, CheckCircle, MagnifyingGlass, ShieldCheck, X } from '@phosphor-icons/react'
import { AppLogo } from './AppLogo'
import {
  actionLabel, filterApps, storeCatalog, storeInstall, storeUnpin, storeUpdate, type StoreApp,
} from '../lib/appStore'

/**
 * App Store sheet. Same shape and chrome as lane A's
 * ConnectSheet so the two read as one flow:
 *
 *   search -> app detail -> what it can do (plain language) -> Allow -> done
 *
 * Install pins the release shown. An update that asks for MORE access shows
 * only the new lines and needs a fresh Allow; one that asks for less applies
 * with a plain Update. Nothing updates on its own.
 */
export function AppStoreSheet({ onClose, onInstalled }: {
  onClose: () => void
  onInstalled?: (slug: string) => void
}) {
  const [apps, setApps] = useState<StoreApp[] | null>(null)
  const [q, setQ] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [picked, setPicked] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [done, setDone] = useState<string | null>(null)
  const inputRef = useRef<HTMLInputElement | null>(null)

  const load = (signal?: AbortSignal) =>
    storeCatalog(signal)
      .then(r => setApps(r.apps || []))
      .catch(e => { if (!signal?.aborted) setError(String(e?.message || e)) })

  useEffect(() => {
    const ac = new AbortController()
    load(ac.signal)
    return () => ac.abort()
  }, [])

  useEffect(() => { if (!picked) inputRef.current?.focus() }, [picked])

  const shown = useMemo(() => filterApps(apps || [], q), [apps, q])
  const app = picked ? (apps || []).find(a => a.slug === picked) || null : null

  const act = async (a: StoreApp) => {
    setBusy(true)
    setError(null)
    try {
      if (a.installed) await storeUpdate(a.slug, true)
      else await storeInstall(a.slug, true)
      setDone(a.installed ? `${a.name} is updated to ${a.update?.release.version}.` : `${a.name} is installed.`)
      onInstalled?.(a.slug)
      await load()
    } catch (e: any) {
      setError(String(e?.message || e))
    } finally {
      setBusy(false)
    }
  }

  const unpin = async (a: StoreApp) => {
    setBusy(true)
    setError(null)
    try {
      await storeUnpin(a.slug)
      setDone(`${a.name} is unpinned. You now use it as it is today, with every change its owner makes.`)
      onInstalled?.(a.slug)
      // No reload while this page is open: an app without a usable release
      // leaves the list, and the confirmation would vanish with it.
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="App Store"
      className="va-fixed fixed inset-0 z-[130] flex items-end justify-center bg-black/55 backdrop-blur-sm sm:items-center"
      onClick={e => { if (e.target === e.currentTarget) onClose() }}
    >
      <div className="va-cap flex max-h-[92vh] w-full max-w-[30rem] flex-col overflow-hidden rounded-t-3xl border border-line bg-surface shadow-soft sm:rounded-3xl">
        <header className="flex items-center gap-2 border-b border-line px-4 py-3">
          {app ? (
            <button
              type="button" onClick={() => { setPicked(null); setDone(null); setError(null); load() }} aria-label="Back"
              className="inline-flex size-8 items-center justify-center rounded-pill text-ink-muted transition hover:bg-bubble hover:text-ink"
            >
              <ArrowLeft size={16} weight="bold" />
            </button>
          ) : (
            <button
              type="button" onClick={onClose} aria-label="Close"
              className="inline-flex size-8 items-center justify-center rounded-pill text-ink-muted transition hover:bg-bubble hover:text-ink"
            >
              <X size={16} weight="bold" />
            </button>
          )}
          <h2 className="flex-1 text-center text-[14px] font-medium text-ink">{app ? app.name : 'App Store'}</h2>
          <span className="size-8" />
        </header>

        {!app && (
          <div className="border-b border-line px-4 py-3">
            <label className="flex items-center gap-2 rounded-2xl border border-line bg-canvas px-3 py-2.5 focus-within:border-blue">
              <MagnifyingGlass size={16} className="shrink-0 text-ink-muted" />
              <input
                ref={inputRef}
                type="search"
                value={q}
                onChange={e => setQ(e.target.value)}
                placeholder="Search apps your team shares"
                aria-label="Search apps"
                className="min-w-0 flex-1 bg-transparent text-[15px] text-ink outline-none placeholder:text-ink-muted"
              />
            </label>
          </div>
        )}

        <div className="min-h-0 flex-1 overflow-y-auto">
          {error && (
            <p role="alert" className="m-4 rounded-xl bg-orange-soft px-3 py-2 text-[12px] text-orange-deep">
              {error}
            </p>
          )}
          {!apps && !error && (
            <div className="space-y-3 p-5" aria-busy="true">
              {[0, 1, 2].map(i => <span key={i} className="block h-12 w-full animate-pulse rounded-2xl bg-line" />)}
            </div>
          )}
          {!app && apps && shown.length === 0 && (
            <p className="p-6 text-center text-[13px] text-ink-muted">
              {q.trim() ? `Nothing matches "${q.trim()}". Try a simpler word.` : 'No apps have been shared with you yet.'}
            </p>
          )}
          {!app && apps && shown.length > 0 && (
            <ul className="divide-y divide-line" data-testid="store-apps">
              {shown.map(a => {
                const label = actionLabel(a)
                return (
                  <li key={a.slug}>
                    <button
                      type="button"
                      onClick={() => setPicked(a.slug)}
                      className="flex w-full items-center gap-3 px-4 py-3 text-left transition hover:bg-bubble"
                    >
                      <AppLogo slug={a.icon || a.slug} name={a.name} />
                      <span className="min-w-0 flex-1">
                        <span className="block text-[15px] font-medium leading-tight text-ink">{a.name}</span>
                        <span className="mt-0.5 block truncate text-[12px] leading-snug text-ink-muted">
                          {a.description || a.category}
                        </span>
                      </span>
                      {label === 'Installed' ? (
                        <span className="inline-flex shrink-0 items-center gap-1 rounded-pill bg-green-soft px-2 py-0.5 text-2xs font-medium text-green-deep">
                          <CheckCircle size={12} weight="fill" /> Installed
                        </span>
                      ) : (
                        <span className="shrink-0 rounded-pill bg-blue px-3 py-1 text-[12px] font-semibold text-on-blue">{label}</span>
                      )}
                    </button>
                  </li>
                )
              })}
            </ul>
          )}

          {app && <Detail app={app} busy={busy} done={done} onAct={() => act(app)} onUnpin={() => unpin(app)} />}
        </div>
      </div>
    </div>
  )
}

function Detail({ app, busy, done, onAct, onUnpin }: {
  app: StoreApp; busy: boolean; done: string | null; onAct: () => void; onUnpin: () => void
}) {
  const updating = !!app.installed && !!app.update
  const lines = updating ? app.update!.diff.added : app.access
  const removed = updating ? app.update!.diff.removed : []
  const needsAllow = updating ? app.update!.diff.needs_grant : app.access.length > 0
  const version = updating ? app.update!.release.version : app.latest.version
  const notes = updating ? app.update!.release.notes : app.latest.notes

  return (
    <div className="space-y-4 p-4" data-testid="store-detail">
      <div className="flex items-center gap-3">
        <AppLogo slug={app.icon || app.slug} name={app.name} />
        <div className="min-w-0">
          <p className="text-[15px] font-medium text-ink">{app.name}</p>
          <p className="text-[12px] text-ink-muted">
            Version {version}{app.publisher ? ` · by ${app.publisher}` : ''}
          </p>
          {app.provenance && <p className="text-[12px] text-ink-muted">{app.provenance}</p>}
        </div>
      </div>
      {app.description && <p className="text-[13px] text-ink">{app.description}</p>}
      {notes && <p className="rounded-xl bg-canvas px-3 py-2 text-[12px] text-ink-muted">What's new: {notes}</p>}

      {app.problem && !done && (
        <p role="alert" className="rounded-xl bg-orange-soft px-3 py-2 text-[12px] text-orange-deep">{app.problem}</p>
      )}

      {done ? (
        <p className="flex items-center gap-2 rounded-xl bg-green-soft px-3 py-2 text-[13px] text-green-deep" role="status">
          <CheckCircle size={16} weight="fill" /> {done}
        </p>
      ) : app.installed && !app.update ? (
        !app.problem && <p className="text-[13px] text-ink-muted">You have version {app.installed}, the newest one.</p>
      ) : (
        <>
          <section aria-label="What this app can do">
            <h3 className="mb-2 flex items-center gap-1.5 text-[13px] font-medium text-ink">
              <ShieldCheck size={16} className="text-blue" />
              {updating
                ? (needsAllow ? 'This update asks for more access' : 'This update asks for nothing new')
                : (needsAllow ? 'If you install it, this app can:' : 'This app asks for no extra access.')}
            </h3>
            {lines.length > 0 && (
              <ul className="space-y-1.5" data-testid="store-access">
                {lines.map(l => (
                  <li key={l} className="rounded-xl border border-line px-3 py-2 text-[13px] text-ink">{l}</li>
                ))}
              </ul>
            )}
            {removed.length > 0 && (
              <ul className="mt-2 space-y-1 text-[12px] text-ink-muted" data-testid="store-removed">
                {removed.map(l => <li key={l}>{l}</li>)}
              </ul>
            )}
          </section>
          <button
            type="button"
            disabled={busy}
            onClick={onAct}
            className="w-full rounded-pill bg-blue px-4 py-2.5 text-[14px] font-semibold text-on-blue transition disabled:opacity-60"
          >
            {busy ? 'Working…' : needsAllow ? (updating ? 'Allow and update' : 'Allow and install') : (updating ? 'Update' : 'Install')}
          </button>
          <p className="text-center text-[11px] text-ink-muted">
            {updating ? 'Your current version keeps working until you update.' : `You get exactly version ${version}. Updates wait for your OK.`}
          </p>
        </>
      )}

      {app.installed && !done && (
        <div className="border-t border-line pt-3 text-center">
          <button
            type="button" disabled={busy} onClick={onUnpin}
            className="rounded-pill px-3 py-1.5 text-[13px] font-medium text-ink-muted underline transition hover:text-ink disabled:opacity-60"
          >
            Unpin from version {app.installed}
          </button>
          <p className="text-[11px] text-ink-muted">You then use the app as it is now, with every change its owner makes.</p>
        </div>
      )}
    </div>
  )
}
