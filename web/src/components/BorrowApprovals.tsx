import { useEffect, useState } from 'react'
import {
  getBorrowRequests,
  approveBorrow,
  denyBorrow,
  takeBackBorrow,
  answerPastUse,
  type BorrowRequestsPayload,
} from '../lib/api'

/**
 * The OWNER side of "Ask me first" on a shared sign-in: who is asking, and who
 * already has a yes, which lasts until it is taken back here. Hides itself when
 * there is neither. With `slug`, only that connection's.
 *
 * Security is server-side: every action checks that the signed-in person owns
 * the connection. This component only renders what the API returns.
 */

const loud = 'min-h-9 rounded-full bg-ink px-3 py-1 text-[13px] font-medium text-canvas transition hover:opacity-90 disabled:opacity-50'
const quiet = 'min-h-9 rounded-full border border-line px-3 py-1 text-[13px] font-medium text-ink-muted transition hover:text-ink disabled:opacity-50'

export function BorrowApprovals({ slug }: { slug?: string }) {
  const [data, setData] = useState<BorrowRequestsPayload | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const load = (signal?: AbortSignal) =>
    getBorrowRequests(signal)
      .then(setData)
      .catch(e => {
        if (signal?.aborted) return
        setErr(e instanceof Error ? e.message : 'Could not load requests')
      })

  useEffect(() => {
    const ctrl = new AbortController()
    void load(ctrl.signal)
    return () => ctrl.abort()
  }, [])

  async function run(key: string, act: () => Promise<unknown>) {
    setBusy(key)
    setErr(null)
    try {
      await act()
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'That did not go through.')
    }
    await load() // also after a refusal: someone else may have answered first
    setBusy(null)
  }

  const mine = <T extends { slug: string }>(rows?: T[]) =>
    (rows ?? []).filter(r => !slug || r.slug === slug)
  const incoming = mine(data?.incoming)
  const granted = mine(data?.granted)
  const past = mine(data?.past)

  if (!incoming.length && !granted.length && !past.length) {
    return err ? <p role="alert" className="px-1 text-[12px] text-red-500">{err}</p> : null
  }

  return (
    <section
      aria-label="Requests to use your sign-ins"
      className={slug ? 'flex flex-col gap-3 pt-1' : 'flex flex-col gap-3 rounded-2xl border border-line bg-surface p-4'}
    >
      {err && <p role="alert" className="px-1 text-[12px] text-red-500">{err}</p>}
      {past.length > 0 && (
        <div>
          <div className="flex items-baseline justify-between px-1">
            <h2 className="text-2xs font-medium uppercase tracking-wide text-ink-muted">
              Used before this update
            </h2>
            <span className="text-2xs text-ink-muted tnum">{past.length} to answer</span>
          </div>
          <p className="mt-1 px-1 text-[13px] text-ink-muted">
            Neo now asks you before a member uses these shared sign-ins. Until you answer, their
            Neo can’t use them. Nothing was deleted, and sign-ins people connected themselves
            still work.
          </p>
          <ul className="mt-2 flex flex-col gap-2">
            {past.map(p => {
              const key = `past ${p.slug} ${p.person}`
              return (
                <li key={key} className="flex flex-wrap items-center gap-3 rounded-xl bg-canvas px-3 py-2.5">
                  <div className="min-w-0 flex-1 basis-52">
                    <p className="text-[14px] text-ink [overflow-wrap:anywhere]">
                      <span className="font-medium">{p.person}</span>
                      <span className="text-ink-muted"> · {p.label}</span>
                    </p>
                    {p.last_used ? (
                      <p className="mt-0.5 text-[12px] text-ink-muted">
                        Last used {new Date(p.last_used * 1000).toLocaleDateString()}
                      </p>
                    ) : null}
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <button type="button" disabled={busy !== null} className={quiet}
                      aria-label={`Refuse ${p.person} for ${p.label}`}
                      onClick={() => run(key, () => answerPastUse(p.slug, p.person, false))}>
                      Refuse
                    </button>
                    <button type="button" disabled={busy !== null} className={loud}
                      aria-label={`Approve ${p.person} for ${p.label}`}
                      onClick={() => run(key, () => answerPastUse(p.slug, p.person, true))}>
                      Approve
                    </button>
                  </div>
                </li>
              )
            })}
          </ul>
          {past.length > 1 && (
            <button type="button" disabled={busy !== null} className={`${quiet} mt-2`}
              onClick={() => run('past all', async () => {
                for (const p of past) await answerPastUse(p.slug, p.person, true)
              })}>
              Approve all {past.length}
            </button>
          )}
        </div>
      )}
      {incoming.length > 0 && (
        <div>
          <div className="flex items-baseline justify-between px-1">
            <h2 className="text-2xs font-medium uppercase tracking-wide text-ink-muted">
              Access requests
            </h2>
            <span className="text-2xs text-ink-muted tnum">{incoming.length} pending</span>
          </div>
          <ul className="mt-2 flex flex-col gap-2">
            {incoming.map(req => (
              <li
                key={req.id}
                className="flex flex-wrap items-center gap-3 rounded-xl bg-canvas px-3 py-2.5"
              >
                <div className="min-w-0 flex-1 basis-52">
                  <p className="text-[14px] text-ink [overflow-wrap:anywhere]">
                    <span className="font-medium">{req.requester_email}</span>
                    <span className="text-ink-muted"> wants to use the shared </span>
                    <span className="font-medium">{req.label}</span>
                    <span className="text-ink-muted"> sign-in</span>
                  </p>
                  {req.reason && (
                    <p className="mt-0.5 text-[12px] text-ink-muted [overflow-wrap:anywhere]">“{req.reason}”</p>
                  )}
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  <button type="button" disabled={busy !== null} className={quiet}
                    onClick={() => run(req.id, () => denyBorrow(req.id))}>
                    Deny
                  </button>
                  <button
                    type="button"
                    disabled={busy !== null}
                    onClick={() => run(req.id, () => approveBorrow(req.id))}
                    className={loud}
                  >
                    Approve
                  </button>
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}
      {granted.length > 0 && (
        <div>
          <h2 className="px-1 text-2xs font-medium uppercase tracking-wide text-ink-muted">
            You said yes to
          </h2>
          <ul className="mt-2 flex flex-col gap-2">
            {granted.map(g => {
              const key = `${g.slug} ${g.borrower_email}`
              return (
                <li key={key} className="flex flex-wrap items-center gap-3 rounded-xl bg-canvas px-3 py-2">
                  <p className="min-w-0 flex-1 basis-52 text-[14px] text-ink [overflow-wrap:anywhere]">
                    {g.borrower_email}
                    <span className="text-ink-muted"> · {g.label}</span>
                  </p>
                  <button type="button" disabled={busy !== null} className={quiet}
                    aria-label={`Take back ${g.label} from ${g.borrower_email}`}
                    onClick={() => run(key, () => takeBackBorrow(g.slug, g.borrower_email))}>
                    Take back
                  </button>
                </li>
              )
            })}
          </ul>
        </div>
      )}
    </section>
  )
}
