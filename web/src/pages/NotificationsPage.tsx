import { useCallback, useEffect, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import clsx from 'clsx'
import { CheckCircle } from '@phosphor-icons/react'
import {
  getNotifications,
  markNotificationsRead,
  NOTIFICATION_KINDS,
  type NotificationRow,
} from '../lib/api'
import { closedLabel, kindStyle, openNotificationUrl } from '../lib/notificationKinds'
import { fmtRelative } from '../lib/live'
import { useRefreshHandler } from '../lib/refresh'
import { TopBar } from '../components/TopBar'

/**
 * Every notification, filterable by type and state, sortable by age.
 * Default is UNREAD, like the bell (owner:
 * read rows remove themselves from the lists); open / closed / all are the
 * history: closed rows stay, dimmed, with why they closed ("Closed · sent").
 * Filters live in the URL (?kind=reminder&state=open&order=oldest) so a
 * reminder's own link can land here already filtered.
 */
type StateFilter = 'unread' | 'open' | 'closed' | 'all'
const POLL_MS = 30_000

export function NotificationsPage() {
  const [params, setParams] = useSearchParams()
  const navigate = useNavigate()
  const kinds = (params.get('kind') || '')
    .split(',')
    .filter(k => (NOTIFICATION_KINDS as readonly string[]).includes(k))
  const stateParam = params.get('state')
  const state: StateFilter =
    stateParam === 'open' || stateParam === 'closed' || stateParam === 'all' ? stateParam : 'unread'
  const order = params.get('order') === 'oldest' ? 'oldest' : 'newest'

  const [rows, setRows] = useState<NotificationRow[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  const kindKey = kinds.join(',')
  const load = useCallback(
    (signal?: AbortSignal) =>
      getNotifications(200, signal, {
        kinds: kindKey ? kindKey.split(',') : undefined,
        state,
        order,
      })
        .then(r => {
          setRows(r.notifications ?? [])
          setError(null)
        })
        .catch(e => {
          if ((e as Error)?.name !== 'AbortError') setError(String((e as Error)?.message || e))
        }),
    [kindKey, state, order],
  )

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal)
    const iv = window.setInterval(() => load(), POLL_MS)
    return () => {
      ctrl.abort()
      window.clearInterval(iv)
    }
  }, [load])

  useRefreshHandler(() => load())

  const setParam = (key: string, value: string | null) => {
    const next = new URLSearchParams(params)
    if (value) next.set(key, value)
    else next.delete(key)
    setParams(next, { replace: true })
  }

  const toggleKind = (k: string) => {
    const set = new Set(kinds)
    if (set.has(k)) set.delete(k)
    else set.add(k)
    setParam('kind', [...set].join(',') || null)
  }

  const openRow = (n: NotificationRow) => {
    if (n.read_at == null) {
      const now = Math.floor(Date.now() / 1000)
      setRows(prev =>
        state === 'unread'
          ? (prev?.filter(r => r.id !== n.id) ?? prev)
          : (prev?.map(r => (r.id === n.id ? { ...r, read_at: now } : r)) ?? prev),
      )
      markNotificationsRead([n.id]).catch(() => {})
    }
    if (n.url) openNotificationUrl(n.url, navigate)
  }

  const chip = (active: boolean) =>
    clsx(
      'inline-flex items-center gap-1.5 rounded-pill border px-3 py-1 text-[12px] font-medium transition',
      active ? 'border-ink bg-ink text-canvas' : 'border-line bg-surface text-ink-soft hover:bg-bubble',
    )

  return (
    <main className="min-h-app bg-canvas text-ink">
      <TopBar title="Notifications" meta={rows && `${rows.length} shown`} />

      <div className="mx-auto flex max-w-[48rem] flex-wrap items-center gap-2 px-4 pt-4 sm:px-8">
        <button type="button" className={chip(kinds.length === 0)} onClick={() => setParam('kind', null)}>
          All types
        </button>
        {NOTIFICATION_KINDS.map(k => {
          const { Icon, label } = kindStyle(k)
          return (
            <button
              key={k}
              type="button"
              aria-pressed={kinds.includes(k)}
              className={chip(kinds.includes(k))}
              onClick={() => toggleKind(k)}
            >
              <Icon size={13} weight="bold" />
              {label}
            </button>
          )
        })}
      </div>

      <div className="mx-auto flex max-w-[48rem] flex-wrap items-center gap-3 px-4 pt-3 sm:px-8">
        <div role="group" aria-label="State" className="inline-flex rounded-pill border border-line bg-surface p-0.5">
          {(['unread', 'open', 'closed', 'all'] as const).map(s => (
            <button
              key={s}
              type="button"
              aria-pressed={state === s}
              onClick={() => setParam('state', s === 'unread' ? null : s)}
              className={clsx(
                'rounded-pill px-3 py-1 text-[12px] font-medium capitalize',
                state === s ? 'bg-bubble text-ink' : 'text-ink-muted hover:text-ink',
              )}
            >
              {s}
            </button>
          ))}
        </div>
        <label className="ml-auto flex items-center gap-1.5 text-[12px] text-ink-muted">
          Sort
          <select
            value={order}
            onChange={e => setParam('order', e.target.value === 'oldest' ? 'oldest' : null)}
            className="rounded-lg border border-line bg-surface px-2 py-1 text-[12px] text-ink"
          >
            <option value="newest">Newest first</option>
            <option value="oldest">Oldest first</option>
          </select>
        </label>
      </div>

      {error ? (
        <div className="mx-auto max-w-[48rem] px-4 py-16 text-center sm:px-8">
          <p className="text-[15px] font-medium text-ink">Couldn't load notifications</p>
          <p className="mt-1 text-[13px] text-ink-muted">{error}</p>
        </div>
      ) : !rows ? (
        <div className="mx-auto max-w-[48rem] px-4 py-16 text-center text-[13px] text-ink-muted sm:px-8">Loading…</div>
      ) : rows.length === 0 ? (
        <div className="mx-auto max-w-[48rem] px-4 py-16 text-center sm:px-8">
          <CheckCircle size={28} className="mx-auto text-green-deep" />
          <p className="mt-2 text-[15px] font-medium text-ink">
            {state === 'unread' || state === 'open' ? "Nothing's waiting on you" : 'Nothing here'}
          </p>
        </div>
      ) : (
        <ul className="mx-auto flex max-w-[48rem] flex-col gap-2 px-4 py-4 sm:px-8">
          {rows.map(n => {
            const { Icon, bg, fg, label } = kindStyle(n.kind)
            const closed = closedLabel(n)
            const unread = n.read_at == null && !closed
            return (
              <li key={n.id}>
                <button
                  type="button"
                  onClick={() => openRow(n)}
                  className={clsx(
                    'flex w-full items-start gap-3 rounded-2xl border border-line bg-surface p-3.5 text-left transition hover:bg-bubble/60',
                    closed && 'opacity-60',
                  )}
                >
                  <span
                    title={label}
                    className={clsx('mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-pill', bg)}
                  >
                    <Icon size={15} weight="bold" className={fg} />
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className={clsx('block text-[14px] leading-snug text-ink', unread ? 'font-semibold' : 'font-medium')}>
                      {n.title}
                    </span>
                    {n.body && <span className="mt-0.5 block text-[13px] leading-snug text-ink-muted">{n.body}</span>}
                    <span className="mt-1.5 flex flex-wrap items-center gap-2 text-2xs text-ink-muted">
                      <span>{label}</span>
                      <span aria-hidden="true">·</span>
                      <span className="tnum">{fmtRelative(n.created_at)}</span>
                      {n.task_number != null && (
                        <>
                          <span aria-hidden="true">·</span>
                          <span>Task #{n.task_number}</span>
                        </>
                      )}
                      {closed && (
                        <span className="rounded-pill bg-green-soft px-2 py-0.5 font-medium text-green-deep">{closed}</span>
                      )}
                    </span>
                  </span>
                  {unread && <span className="mt-2 h-2 w-2 shrink-0 rounded-pill bg-blue" />}
                </button>
              </li>
            )
          })}
        </ul>
      )}
    </main>
  )
}
