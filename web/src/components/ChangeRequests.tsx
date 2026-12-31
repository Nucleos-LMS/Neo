import { useCallback, useEffect, useState } from 'react'
import clsx from 'clsx'
import { Link } from 'react-router-dom'
import { NotePencil } from '@phosphor-icons/react'
import {
  listChangeRequests, editChangeRequest, withdrawChangeRequest,
  declineChangeRequest, buildChangeRequest,
  type ChangeRequest,
} from '../lib/api'

/**
 * Neo change requests — the requester-side half of self-modification.
 *
 * This section renders for
 * EVERYONE: your own requests with edit/withdraw while they are still open,
 * and — for a super admin — everyone's, with Build (hand it to Neo on a
 * selfmod branch) and Decline.
 */

const STATUS_LABEL: Record<string, string> = {
  filed: 'waiting for review',
  building: 'being built',
  done: 'shipped',
  declined: 'declined',
  withdrawn: 'withdrawn',
}

function statusTone(s: string): string {
  if (s === 'done') return 'text-sage-deep'
  if (s === 'declined') return 'text-red'
  if (s === 'building') return 'text-ink'
  return 'text-ink-muted'
}

/** "task #123" inside a result string becomes a link to that task. */
function taskLink(result: string | null) {
  const m = /task #(\d+)/.exec(result || '')
  if (!m) return result
  const [before, after] = (result || '').split(m[0])
  return (
    <>
      {before}
      <Link to={`/tasks/${m[1]}`} className="underline">task #{m[1]}</Link>
      {after}
    </>
  )
}

export function ChangeRequests() {
  const [rows, setRows] = useState<ChangeRequest[] | null>(null)
  const [canReview, setCanReview] = useState(false)
  const [editing, setEditing] = useState<string | null>(null)
  const [draftSummary, setDraftSummary] = useState('')
  const [draftDetails, setDraftDetails] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const r = await listChangeRequests()
      setRows(r.requests ?? [])
      setCanReview(Boolean(r.can_review))
    } catch {
      setRows([])   // unauthenticated / transient: render the empty state
    }
  }, [])

  useEffect(() => { void load() }, [load])

  const startEdit = (r: ChangeRequest) => {
    setEditing(r.request_id)
    setDraftSummary(r.summary)
    setDraftDetails(r.details || '')
  }

  const saveEdit = async (rid: string) => {
    setBusy(rid); setError(null)
    try {
      const r = await editChangeRequest(rid, { summary: draftSummary, details: draftDetails })
      if (r?.error) setError(r.detail || r.error)
      else setEditing(null)
      await load()
    } catch (e) {
      setError((e as Error)?.message || 'Could not save')
    } finally { setBusy(null) }
  }

  const act = async (rid: string, fn: () => Promise<{ error?: string; detail?: string }>) => {
    setBusy(rid); setError(null)
    try {
      const r = await fn()
      if (r?.error) setError(r.detail || r.error)
      await load()
    } catch (e) {
      setError((e as Error)?.message || 'Request failed')
    } finally { setBusy(null) }
  }

  if (rows === null) return null

  return (
    <section className="mt-6 rounded-card border border-line bg-paper p-5">
      <h2 className="flex items-center gap-2 text-[15px] font-medium text-ink">
        <NotePencil size={16} weight="bold" className="text-ink-muted" />
        Neo change requests
      </h2>
      <p className="mt-1 text-[13px] text-ink-muted">
        {canReview
          ? 'Changes people have asked for to Neo itself. Build hands one to Neo on an approval-gated branch; nothing ships without your tap.'
          : 'Changes you’ve asked for to Neo itself. A super admin reviews each one; you can edit or withdraw a request until it’s picked up.'}
      </p>

      {error && <p className="mt-2 text-[13px] text-red">{error}</p>}

      {rows.length === 0 && (
        <p className="mt-3 text-[13px] text-ink-muted">
          Nothing here yet. Ask Neo for a change in any conversation — if it
          touches Neo itself, it lands here for review.
        </p>
      )}

      <ul className="mt-3 flex flex-col gap-3">
        {rows.map(r => {
          const open = r.status === 'filed'
          // A non-reviewer only ever receives their own rows; a reviewer can
          // act on every row (a super admin editing wording belongs in Build's
          // conversation, so Edit stays requester-side).
          const mine = !canReview
          return (
            <li key={r.request_id}
                className="flex flex-col gap-1.5 rounded-card border border-line bg-canvas px-3 py-2.5">
              {editing === r.request_id ? (
                <div className="flex flex-col gap-2">
                  <input
                    value={draftSummary}
                    onChange={e => setDraftSummary(e.target.value)}
                    className="rounded border border-line bg-paper px-2 py-1.5 text-[13px] text-ink"
                    placeholder="One-line summary"
                  />
                  <textarea
                    value={draftDetails}
                    onChange={e => setDraftDetails(e.target.value)}
                    rows={4}
                    className="rounded border border-line bg-paper px-2 py-1.5 text-[13px] text-ink"
                    placeholder="Exactly what to change and why"
                  />
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      disabled={busy === r.request_id || !draftSummary.trim()}
                      onClick={() => void saveEdit(r.request_id)}
                      className="rounded-pill bg-echo-deep px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-on-echo-deep disabled:opacity-50"
                    >Save</button>
                    <button
                      type="button"
                      onClick={() => setEditing(null)}
                      className="rounded-pill border border-line px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-ink-muted"
                    >Cancel</button>
                  </div>
                </div>
              ) : (
                <>
                  <div className="flex flex-wrap items-baseline justify-between gap-2">
                    <span className="min-w-0 text-[13px] font-medium text-ink">{r.summary}</span>
                    <span className={clsx('shrink-0 text-2xs font-medium', statusTone(r.status))}>
                      {STATUS_LABEL[r.status] || r.status}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-baseline gap-x-2 text-2xs text-ink-muted">
                    {canReview && <span>{r.requester_id}</span>}
                    <time dateTime={new Date(r.created_at * 1000).toISOString()}>
                      {new Date(r.created_at * 1000).toLocaleString(undefined,
                        { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })}
                    </time>
                    <code className="text-[10.5px]">{r.request_id}</code>
                  </div>
                  {r.details && (
                    <p className="whitespace-pre-wrap text-[12.5px] leading-snug text-ink-soft">
                      {r.details.length > 400 ? r.details.slice(0, 400) + '…' : r.details}
                    </p>
                  )}
                  {r.result && (
                    <p className="text-2xs text-ink-muted">{taskLink(r.result)}</p>
                  )}
                  {open && (
                    <div className="mt-1 flex items-center gap-2">
                      {canReview && (
                        <button
                          type="button"
                          disabled={busy === r.request_id}
                          onClick={() => void act(r.request_id, () => buildChangeRequest(r.request_id))}
                          className="rounded-pill bg-echo-deep px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-on-echo-deep disabled:opacity-50"
                        >Build</button>
                      )}
                      {mine && (
                        <button
                          type="button"
                          disabled={busy === r.request_id}
                          onClick={() => startEdit(r)}
                          className="rounded-pill border border-line px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-ink-muted"
                        >Edit</button>
                      )}
                      <button
                        type="button"
                        disabled={busy === r.request_id}
                        onClick={() => void act(r.request_id, () =>
                          canReview && !mine
                            ? declineChangeRequest(r.request_id, '')
                            : withdrawChangeRequest(r.request_id))}
                        className="ml-auto rounded-pill border border-line px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-ink-muted"
                      >{canReview && !mine ? 'Decline' : 'Withdraw'}</button>
                    </div>
                  )}
                </>
              )}
            </li>
          )
        })}
      </ul>
    </section>
  )
}

/**
 * The act-on-it half of a change-request row, split out so the unified Build
 * list (pages/settings/BuildPage) is also the review queue — seeing that three
 * requests are waiting on you is only useful if you can act where you see it.
 *
 * Renders nothing once a request is out of the open state, so a shipped or
 * declined row stays a plain, quiet link into its thread.
 */
export function ChangeRequestActions(
  { request, canReview, onChanged }:
  { request: ChangeRequest; canReview: boolean; onChanged: () => void | Promise<void> },
) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [editing, setEditing] = useState(false)
  const [summary, setSummary] = useState(request.summary)
  const [details, setDetails] = useState(request.details || '')

  if (request.status !== 'filed') return null
  const mine = !canReview

  const act = async (fn: () => Promise<{ error?: string; detail?: string }>) => {
    setBusy(true); setError(null)
    try {
      const r = await fn()
      if (r?.error) setError(r.detail || r.error)
      else await onChanged()
    } catch (e) {
      setError((e as Error)?.message || 'Request failed')
    } finally { setBusy(false) }
  }

  const btn = 'rounded-pill px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide disabled:opacity-50'

  return (
    <div className="border-t border-line px-4 py-2.5">
      {error && <p className="mb-2 text-2xs text-red">{error}</p>}
      {editing ? (
        <div className="flex flex-col gap-2">
          <input
            value={summary} onChange={e => setSummary(e.target.value)}
            className="rounded border border-line bg-canvas px-2 py-1.5 text-[13px] text-ink"
            placeholder="One-line summary"
          />
          <textarea
            value={details} onChange={e => setDetails(e.target.value)} rows={4}
            className="rounded border border-line bg-canvas px-2 py-1.5 text-[13px] text-ink"
            placeholder="Exactly what to change and why"
          />
          <div className="flex items-center gap-2">
            <button
              type="button" disabled={busy || !summary.trim()}
              onClick={() => void act(async () => {
                const r = await editChangeRequest(request.request_id, { summary, details })
                if (!r?.error) setEditing(false)
                return r
              })}
              className={clsx(btn, 'bg-echo-deep text-on-echo-deep')}
            >Save</button>
            <button type="button" onClick={() => setEditing(false)}
                    className={clsx(btn, 'border border-line text-ink-muted')}>Cancel</button>
          </div>
        </div>
      ) : (
        <div className="flex items-center gap-2">
          {canReview && (
            <button
              type="button" disabled={busy}
              onClick={() => void act(() => buildChangeRequest(request.request_id))}
              className={clsx(btn, 'bg-echo-deep text-on-echo-deep')}
            >Build</button>
          )}
          {mine && (
            <button type="button" disabled={busy} onClick={() => setEditing(true)}
                    className={clsx(btn, 'border border-line text-ink-muted')}>Edit</button>
          )}
          <button
            type="button" disabled={busy}
            onClick={() => void act(() => canReview && !mine
              ? declineChangeRequest(request.request_id, '')
              : withdrawChangeRequest(request.request_id))}
            className={clsx(btn, 'ml-auto border border-line text-ink-muted')}
          >{canReview && !mine ? 'Decline' : 'Withdraw'}</button>
        </div>
      )}
    </div>
  )
}
