import { useCallback, useEffect, useState } from 'react'
import clsx from 'clsx'
import {
  File as FileIcon,
  FolderSimple,
  ArrowSquareOut,
  Warning,
} from '@phosphor-icons/react'
import { useRefreshHandler } from '../lib/refresh'
import { getFiles, type FilesPayload, type FileRow } from '../lib/api'
import { TopBar } from '../components/TopBar'

/**
 * Files surface (B3). Consumes /api/files — the same
 * `neo_aggregator.unified_files` projection the Jinja /files view renders:
 * one flat list of files pulled across the connected sources (Drive,
 * SharePoint, OneDrive, Notion), each with a name, origin source, folder,
 * modified date, and a link out to the original.
 *
 * Read-only. A source chip row filters the list to a single origin (or
 * "all"); per-source fetch failures surface as inline banners rather than
 * blanking the whole page, so a Notion outage still shows Drive files.
 */

type SourceMeta = { label: string; color: string; bg: string }

const SOURCE_META: Record<string, SourceMeta> = {
  drive: { label: 'Drive', color: 'text-green-deep', bg: 'bg-green-soft' },
  sharepoint: { label: 'SharePoint', color: 'text-blue-deep', bg: 'bg-blue-soft' },
  onedrive: { label: 'OneDrive', color: 'text-blue-deep', bg: 'bg-blue-soft' },
  notion: { label: 'Notion', color: 'text-ink-soft', bg: 'bg-bubble' },
}

function sourceMeta(source: string): SourceMeta {
  const key = (source ?? '').toLowerCase()
  return (
    SOURCE_META[key] ?? {
      label: source || 'Unknown',
      color: 'text-ink-soft',
      bg: 'bg-bubble',
    }
  )
}

export function FilesPage() {
  const [data, setData] = useState<FilesPayload | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [source, setSource] = useState<string>('all')

  // `blank` clears the list first (used on source change for a clean swap);
  // pull-to-refresh re-fetches in place so the list doesn't flash empty.
  const load = useCallback(
    (signal?: AbortSignal, blank = false) => {
      if (blank) {
        setData(null)
        setError(null)
      }
      return getFiles(source === 'all' ? undefined : source, signal)
        .then(r => {
          setData(r)
          setError(null)
        })
        .catch(e => {
          if (signal?.aborted) return
          setError(e instanceof Error ? e.message : 'Failed to load files')
        })
    },
    [source],
  )

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal, true)
    return () => ctrl.abort()
  }, [load])

  useRefreshHandler(() => load())

  const files: FileRow[] = data?.files ?? []
  const errors = data?.errors ?? {}
  const errorEntries = Object.entries(errors)

  // Source chips: the canonical list, plus any source the payload actually
  // returned (so an unexpected origin still gets a filter).
  const known = ['drive', 'sharepoint', 'onedrive', 'notion']
  const seen = new Set<string>(known)
  for (const f of files) if (f.source) seen.add(f.source.toLowerCase())
  const chips = ['all', ...Array.from(seen)]

  return (
    <main className="min-h-app bg-canvas text-ink">
      <TopBar title="Files" meta={data && `${files.length} ${files.length === 1 ? 'file' : 'files'}`} />

      {/* Source filter chips */}
      <div className="mx-auto max-w-[64rem] px-4 pt-4 sm:px-8">
        <div className="flex flex-wrap gap-1.5">
          {chips.map(chip => {
            const active = chip === source
            const label = chip === 'all' ? 'All' : sourceMeta(chip).label
            return (
              <button
                key={chip}
                type="button"
                onClick={() => setSource(chip)}
                className={clsx(
                  'rounded-full px-3 py-1 text-2xs font-medium transition',
                  active
                    ? 'bg-ink text-canvas'
                    : 'bg-bubble text-ink-soft hover:text-ink',
                )}
              >
                {label}
              </button>
            )
          })}
        </div>
      </div>

      {error ? (
        <div className="mx-auto max-w-[64rem] px-4 py-16 text-center sm:px-8">
          <p className="text-[15px] font-medium text-ink">Couldn't load files</p>
          <p className="mt-1 text-[13px] text-ink-muted">{error}</p>
        </div>
      ) : !data ? (
        <ul
          className="mx-auto flex max-w-[64rem] flex-col gap-3 px-4 py-5 sm:px-8"
          aria-busy="true"
        >
          {Array.from({ length: 6 }).map((_, i) => (
            <li key={i} className="rounded-2xl border border-line bg-surface p-4">
              <div className="flex items-center gap-3">
                <span className="size-8 shrink-0 animate-pulse rounded-xl bg-line" />
                <span className="h-3.5 w-48 animate-pulse rounded-pill bg-line" />
              </div>
            </li>
          ))}
        </ul>
      ) : (
        <div className="mx-auto flex max-w-[64rem] flex-col gap-3 px-4 py-5 sm:px-8">
          {/* Per-source error banners — partial failures don't blank the list */}
          {errorEntries.map(([src, message]) => (
            <div
              key={src}
              className="flex items-start gap-2 rounded-2xl border border-line bg-orange-soft/40 px-4 py-3 text-2xs text-ink-soft"
            >
              <Warning
                size={14}
                weight="duotone"
                className="mt-0.5 shrink-0 text-orange"
              />
              <span>
                <span className="font-medium text-ink">{sourceMeta(src).label}:</span>{' '}
                {message || 'Could not load files from this source.'}
              </span>
            </div>
          ))}

          {files.length === 0 ? (
            <div className="py-12 text-center">
              <p className="text-[15px] font-medium text-ink">No files</p>
              <p className="mt-1 text-[13px] text-ink-muted">
                {source === 'all'
                  ? 'Files from your connected sources will show up here.'
                  : `No files from ${sourceMeta(source).label} right now.`}
              </p>
            </div>
          ) : (
            <ul className="flex flex-col gap-3">
              {files.map((file, i) => {
                const meta = sourceMeta(file.source)
                const name = file.name || 'Untitled'
                const hasUrl = typeof file.url === 'string' && file.url.length > 0
                const key = `${file.source}:${file.url || name}:${i}`
                return (
                  <li
                    key={key}
                    className="rounded-2xl border border-line bg-surface p-4 transition"
                  >
                    <div className="flex items-start gap-3">
                      <span className="mt-0.5 grid size-8 shrink-0 place-items-center rounded-xl bg-bubble text-ink-soft">
                        <FileIcon size={17} weight="duotone" />
                      </span>
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-2">
                          {hasUrl ? (
                            <a
                              href={file.url}
                              target="_blank"
                              rel="noreferrer"
                              className="inline-flex items-center gap-1 text-[15px] font-medium text-ink transition hover:text-blue"
                            >
                              <span className="truncate">{name}</span>
                              <ArrowSquareOut
                                size={13}
                                className="shrink-0 text-ink-muted"
                              />
                            </a>
                          ) : (
                            <span className="truncate text-[15px] font-medium text-ink">
                              {name}
                            </span>
                          )}
                          {file.source && (
                            <span
                              className={clsx(
                                'rounded-full px-2 py-0.5 text-2xs font-medium',
                                meta.bg,
                                meta.color,
                              )}
                            >
                              {meta.label}
                            </span>
                          )}
                        </div>
                        {(file.folder || file.modified) && (
                          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-2xs text-ink-muted">
                            {file.folder && (
                              <span className="inline-flex items-center gap-1 truncate">
                                <FolderSimple
                                  size={12}
                                  weight="duotone"
                                  className="shrink-0"
                                />
                                <span className="truncate">{file.folder}</span>
                              </span>
                            )}
                            {file.modified && <span>{file.modified}</span>}
                          </div>
                        )}
                      </div>
                    </div>
                  </li>
                )
              })}
            </ul>
          )}
        </div>
      )}
    </main>
  )
}
