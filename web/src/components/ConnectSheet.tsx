import { useEffect, useMemo, useRef, useState } from 'react'
import { CheckCircle, MagnifyingGlass, X } from '@phosphor-icons/react'
import { AppLogo } from './AppLogo'
import { ConnectWizard } from './ConnectWizard'
import { NotYetTested } from './NotYetTested'
import { connectCatalog, type ConnectTile } from '../lib/api'
import { filterTiles, connectedLabel } from '../lib/connectSheet'

/**
 * ONE connect sheet for every service (slice 4).
 *
 *   Pick (search the catalog) -> sign in -> what you are allowing -> done
 *
 * Pick lives here. Everything after it is ConnectWizard, which already runs
 * the method ladder, the sign-in popup and the verify step; this sheet only
 * adds the front door, and the wizard's back arrow returns to it. Opened with
 * `appId`, the sheet skips Pick (a Connect button on a known app).
 */
export function ConnectSheet({ appId, onClose, onConnected }: {
  appId?: string
  onClose: () => void
  onConnected?: () => void
}) {
  const [picked, setPicked] = useState<string | null>(appId ?? null)
  const [tiles, setTiles] = useState<ConnectTile[] | null>(null)
  const [q, setQ] = useState('')
  const [error, setError] = useState<string | null>(null)
  const inputRef = useRef<HTMLInputElement | null>(null)

  useEffect(() => {
    if (picked || tiles) return
    const ac = new AbortController()
    connectCatalog('', ac.signal)
      .then(r => setTiles(r.apps || []))
      .catch(e => { if (!ac.signal.aborted) setError(String(e?.message || e)) })
    return () => ac.abort()
  }, [picked, tiles])

  useEffect(() => {
    if (!picked) inputRef.current?.focus()
  }, [picked])

  const shown = useMemo(() => filterTiles(tiles || [], q), [tiles, q])

  if (picked) {
    return (
      <ConnectWizard
        appId={picked}
        onClose={onClose}
        onConnected={onConnected}
        onBack={appId ? undefined : () => setPicked(null)}
      />
    )
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Connect an app"
      className="va-fixed fixed inset-0 z-[130] flex items-end justify-center bg-black/55 backdrop-blur-sm sm:items-center"
      onClick={e => { if (e.target === e.currentTarget) onClose() }}
    >
      <div className="va-cap flex max-h-[92vh] w-full max-w-[30rem] flex-col overflow-hidden rounded-t-3xl border border-line bg-surface shadow-soft sm:rounded-3xl">
        <header className="flex items-center gap-2 border-b border-line px-4 py-3">
          <button
            type="button" onClick={onClose} aria-label="Close"
            className="inline-flex size-8 items-center justify-center rounded-pill text-ink-muted transition hover:bg-bubble hover:text-ink"
          >
            <X size={16} weight="bold" />
          </button>
          <h2 className="flex-1 text-center text-[14px] font-medium text-ink">Connect an app</h2>
          <span className="size-8" />
        </header>

        <div className="border-b border-line px-4 py-3">
          <label className="flex items-center gap-2 rounded-2xl border border-line bg-canvas px-3 py-2.5 focus-within:border-blue">
            <MagnifyingGlass size={16} className="shrink-0 text-ink-muted" />
            <input
              ref={inputRef}
              type="search"
              value={q}
              onChange={e => setQ(e.target.value)}
              placeholder="Search apps, like mail or calendar"
              aria-label="Search apps"
              className="min-w-0 flex-1 bg-transparent text-[15px] text-ink outline-none placeholder:text-ink-muted"
            />
          </label>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto">
          {error && (
            <p className="m-4 rounded-xl bg-orange-soft px-3 py-2 text-[12px] text-orange-deep">
              Neo couldn't load the app list. {error}
            </p>
          )}
          {!tiles && !error && (
            <div className="space-y-3 p-5" aria-busy="true">
              {[0, 1, 2].map(i => (
                <span key={i} className="block h-12 w-full animate-pulse rounded-2xl bg-line" />
              ))}
            </div>
          )}
          {tiles && shown.length === 0 && (
            <p className="p-6 text-center text-[13px] text-ink-muted">
              Nothing matches "{q.trim()}". Try a simpler word.
            </p>
          )}
          {tiles && shown.length > 0 && (
            <ul className="divide-y divide-line" data-testid="connect-tiles">
              {shown.map(t => (
                <li key={t.id}>
                  <button
                    type="button"
                    onClick={() => setPicked(t.id)}
                    className="flex w-full items-center gap-3 px-4 py-3 text-left transition hover:bg-bubble"
                  >
                    <AppLogo slug={t.icon || t.id} name={t.name} />
                    <span className="min-w-0 flex-1">
                      <span className="block text-[15px] font-medium leading-tight text-ink">{t.name}</span>
                      <span className="mt-0.5 block truncate text-[12px] leading-snug text-ink-muted">
                        {t.description}
                      </span>
                      {t.not_yet_tested && <NotYetTested />}
                    </span>
                    {t.connected ? (
                      <span className="inline-flex shrink-0 items-center gap-1 rounded-pill bg-green-soft px-2 py-0.5 text-2xs font-medium text-green-deep">
                        <CheckCircle size={12} weight="fill" />
                        {connectedLabel(t)}
                      </span>
                    ) : (
                      <span className="shrink-0 rounded-pill bg-blue px-3 py-1 text-[12px] font-semibold text-on-blue">
                        Connect
                      </span>
                    )}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </div>
  )
}
