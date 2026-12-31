import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { ArrowSquareOut, ArrowUpRight, PuzzlePiece } from '@phosphor-icons/react'
import type { DraftMeta } from '../../lib/api'
import { appSummary, mintAppUrl, type AppSummary } from '../../lib/api'

/**
 * A NEO APP, AS A CARD IN THE THREAD.
 *
 * It lets the reader reopen an app from the thread and see its current
 * version number.
 *
 * Same discipline as the thread and progress cards: the meta carries a
 * POINTER (the slug) and nothing else worth going stale. An app is edited in
 * place — every push bumps its version — so a version number typed into a
 * chat message is wrong by the next sync. The card re-reads
 * GET /api/apps/{slug}/summary on render instead, which is also where the
 * access check happens: against the VIEWER's session, not the thread's owner.
 *
 * "Resume" is an in-app navigation to /apps/{slug} rather than a minted URL,
 * because that page owns the cross-origin iframe and the re-mint-on-stale
 * behaviour. The secondary button opens the same app in its own tab: the tab
 * is opened SYNCHRONOUSLY on the click and pointed at the URL once minted,
 * or a popup blocker eats it.
 */
export function AppCard({ meta }: { meta: DraftMeta | undefined }) {
  const slug = String((meta?.slug as string | undefined) || '').trim().toLowerCase()
  const note = typeof meta?.note === 'string' ? meta.note.trim() : ''
  const [data, setData] = useState<AppSummary | null>(null)
  const [denied, setDenied] = useState(false)
  const [opening, setOpening] = useState(false)
  const alive = useRef(true)

  const load = useCallback(() => {
    if (!slug) return
    appSummary(slug)
      .then(s => {
        if (!alive.current) return
        if (s) setData(s)
        else setDenied(true)
      })
      .catch(() => alive.current && setDenied(true))
  }, [slug])

  useEffect(() => {
    alive.current = true
    load()
    return () => {
      alive.current = false
    }
  }, [load])

  if (!slug) return null

  const name = data?.display_name
    || (typeof meta?.display_name === 'string' ? meta.display_name : '')
    || slug
  const updated = data?.updated_at ? new Date(data.updated_at * 1000) : null

  async function openInTab() {
    if (opening) return
    setOpening(true)
    const tab = window.open('', '_blank')
    try {
      const r = await mintAppUrl(slug)
      if (r.url && tab) tab.location.href = r.url
      else if (tab) tab.close()
    } catch {
      if (tab) tab.close()
    } finally {
      if (alive.current) setOpening(false)
      load()
    }
  }

  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label={`App ${name}`}
        className="ml-12 max-w-[40rem] overflow-hidden rounded-card border border-line bg-paper shadow-soft"
      >
        <Link
          to={`/apps/${encodeURIComponent(slug)}`}
          className="flex items-center gap-2 border-b border-line px-4 py-2.5 transition-colors hover:bg-bubble/60"
        >
          <PuzzlePiece size={14} className="shrink-0 text-ink-muted" />
          <span className="min-w-0 flex-1 truncate text-xs font-medium text-ink">{name}</span>
          {data?.version ? (
            <span className="shrink-0 rounded-pill bg-bubble px-2 py-0.5 text-2xs font-medium text-ink-soft">
              v{data.version}
            </span>
          ) : null}
          {data?.archived ? (
            <span className="shrink-0 rounded-pill bg-bubble px-2 py-0.5 text-2xs text-ink-muted">
              Archived
            </span>
          ) : null}
          <ArrowUpRight size={14} className="shrink-0 text-ink-muted" />
        </Link>

        {note ? (
          <p className="border-b border-line bg-bubble/40 px-4 py-2 text-2xs text-ink-soft">{note}</p>
        ) : null}

        <div className="px-4 py-3">
          {denied ? (
            <p className="text-2xs text-ink-muted">
              This app isn’t shared with you, so there’s nothing to open here.
            </p>
          ) : !data ? (
            <p className="text-2xs text-ink-muted">Loading…</p>
          ) : (
            <>
              <p className="text-2xs text-ink-muted">
                {updated ? `Updated ${updated.toLocaleString()}` : 'Not published yet'}
                {data.files ? ` · ${data.files} file${data.files === 1 ? '' : 's'}` : ''}
                {data.category ? ` · ${data.category}` : ''}
              </p>
              {data.can_open ? (
                <div className="mt-3 flex items-center gap-2">
                  <Link
                    to={`/apps/${encodeURIComponent(slug)}`}
                    className="rounded-pill bg-blue px-3 py-1.5 text-2xs font-medium text-on-blue hover:bg-blue/90"
                  >
                    Resume
                  </Link>
                  <button
                    type="button"
                    onClick={openInTab}
                    disabled={opening}
                    className="inline-flex items-center gap-1 rounded-pill border border-line px-3 py-1.5 text-2xs text-ink-soft hover:bg-bubble/60 disabled:opacity-50"
                  >
                    <ArrowSquareOut size={12} />
                    {opening ? 'Opening…' : 'Open in a tab'}
                  </button>
                </div>
              ) : (
                <p className="mt-2 text-2xs text-ink-muted">
                  This app has no page to open yet.
                </p>
              )}
            </>
          )}
        </div>
      </article>
    </div>
  )
}
