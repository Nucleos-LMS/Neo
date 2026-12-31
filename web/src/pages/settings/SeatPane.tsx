import { useCallback, useEffect, useState } from 'react'
import clsx from 'clsx'
import { AccentButton } from '../../components/ui'
import { Lightning, Warning } from '@phosphor-icons/react'
import { useRefreshHandler } from '../../lib/refresh'
import {
  getSettings,
  updateSettings,
  connectSeat,
  disconnectSeat,
  getSeatUsage,
  type SeatStatus,
  type SeatUsage,
} from '../../lib/api'

/**
 * Your Claude seat — run your own turns on your own seat before the org API key.
 *
 * The owner: *"We could turn on a setting that allows you to use your
 * Claude seat with Claude before going to api ... in personal setting where
 * you could optionally connect personal seated anthropic account to use
 * first."*
 *
 * Two deliberate properties of this pane:
 *
 *  - THE TOKEN IS WRITE-ONLY. It is typed here, POSTed once, and no endpoint
 *    ever returns it — so this pane can show that a seat is connected but can
 *    never show which one. Same discipline as the vault.
 *  - IT IS HONEST ABOUT THE TRADE. Using your seat for Neo spends the same
 *    allowance as your own Claude Code, so the page says so rather than
 *    presenting this as free money.
 */

function fmtTokens(n: number): string {
  if (n >= 1e9) return `${(n / 1e9).toFixed(1)}B`
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`
  return String(n)
}

export function SeatPane() {
  const [seat, setSeat] = useState<SeatStatus | null>(null)
  const [seatFirst, setSeatFirst] = useState(false)
  const [usage, setUsage] = useState<SeatUsage | null>(null)
  const [token, setToken] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // Set when the token was saved but Anthropic could not be reached to
  // confirm it (fail-open). A rejected token never gets here: it is a 400.
  const [note, setNote] = useState<string | null>(null)

  const load = useCallback((signal?: AbortSignal) =>
    Promise.all([getSettings(signal), getSeatUsage(14, signal).catch(() => null)])
      .then(([s, u]) => {
        setSeat(s.seat)
        setSeatFirst(Boolean(s.settings.seat_first))
        setUsage(u)
        setError(null)
      })
      .catch(e => {
        if (signal?.aborted) return
        setError(e instanceof Error ? e.message : 'Could not load seat settings')
      }), [])

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal)
    return () => ctrl.abort()
  }, [load])
  useRefreshHandler(() => load())

  const onConnect = async () => {
    const t = token.trim()
    if (!t) return
    setBusy(true)
    try {
      const r = await connectSeat(t)
      setSeat(r.seat)
      setToken('')          // never keep it in component state
      setError(null)
      setNote(r.seat.verify_note ?? null)
    } catch (e) {
      setNote(null)
      setError(e instanceof Error ? e.message : 'Could not save that token')
    } finally {
      setBusy(false)
    }
  }

  const onDisconnect = async () => {
    setBusy(true)
    try {
      const r = await disconnectSeat()
      setSeat(r.seat)
      setSeatFirst(false)   // the server turns the flag off with the token
      setError(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not disconnect')
    } finally {
      setBusy(false)
    }
  }

  const onToggle = async () => {
    const next = !seatFirst
    setSeatFirst(next)      // optimistic
    try {
      const r = await updateSettings({ seat_first: next })
      setSeatFirst(Boolean(r.settings.seat_first))
    } catch (e) {
      setSeatFirst(!next)   // rollback
      setError(e instanceof Error ? e.message : 'Could not change that setting')
    }
  }

  const seatRow = usage?.by_meter?.seat
  const apiRow = usage?.by_meter?.api

  return (
    <div className="max-w-[46rem]">
      <header className="mb-5">
        <h2 className="text-[17px] font-medium text-ink">Claude seat</h2>
        <p className="mt-1 text-[13px] text-ink-muted">
          Run your turns on your own Claude seat before they bill the
          organization's API key.
        </p>
      </header>

      <div className="flex flex-col gap-4">
        {error && (
          <p className="rounded-card border border-red/30 bg-red-soft/40 px-4 py-2 text-[13px] text-red-deep">
            {error}
          </p>
        )}
        {note && !error && (
          <p className="rounded-card border border-line bg-paper px-4 py-2 text-[13px] text-ink-soft">
            {note}
          </p>
        )}

        {/* --- connect / disconnect --------------------------------------- */}
        <section className="rounded-card border border-line bg-paper p-5">
          <h3 className="text-[15px] font-medium text-ink">Your seat</h3>
          {seat?.connected ? (
            <>
              <p className="mt-1 text-[13px] text-ink-muted">
                Connected{seat.label ? ` — ${seat.label}` : ''}. Neo never
                shows the token back, here or anywhere else.
              </p>
              {seat.exhausted && (
                <p className="mt-3 flex items-start gap-2 rounded-lg bg-orange-soft/50 px-3 py-2 text-2xs font-medium text-orange-deep">
                  <Warning size={14} weight="fill" className="mt-px shrink-0" />
                  <span>
                    Your seat hit its usage limit, so turns are on the API key
                    until it resets. Nothing failed — this is the fallback
                    working.
                  </span>
                </p>
              )}
              <button
                type="button"
                disabled={busy}
                onClick={onDisconnect}
                className="mt-3 rounded-lg border border-line px-3 py-1.5 text-[13px] font-medium text-ink hover:bg-bubble disabled:opacity-60"
              >
                Disconnect
              </button>
            </>
          ) : (
            <>
              <p className="mt-1 text-[13px] text-ink-muted">
                Paste a Claude Code OAuth token. Generate one by running{' '}
                <code className="rounded bg-bubble px-1">claude setup-token</code>{' '}
                on a machine where you're signed in.
              </p>
              <div className="mt-3 flex gap-2">
                <input
                  type="password"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder="sk-ant-oat…"
                  value={token}
                  onChange={e => setToken(e.target.value)}
                  onKeyDown={e => { if (e.key === 'Enter') onConnect() }}
                  className="min-w-0 flex-1 rounded-lg border border-line bg-paper px-3 py-2 text-[14px] text-ink"
                />
                <AccentButton accent="echo" shape="lg" weight="medium" hover="none" className="px-3 py-2 text-[13px]" disabled={busy || !token.trim()}
                  onClick={onConnect}>
                  Connect
                </AccentButton>
              </div>
            </>
          )}
        </section>

        {/* --- the switch ------------------------------------------------- */}
        <section className="rounded-card border border-line bg-paper p-5">
          <div className="flex items-start justify-between gap-4">
            <div className="min-w-0">
              <h3 className="text-[15px] font-medium text-ink">Use my seat first</h3>
              <p className="mt-1 text-[13px] text-ink-muted">
                Your turns authenticate with your seat and fall back to the
                organization's API key the moment the seat is rate-limited.
                Only your own turns — this never spends anyone else's seat.
              </p>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={seatFirst}
              disabled={!seat?.connected}
              onClick={onToggle}
              className={clsx(
                'relative mt-0.5 inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                seatFirst ? 'bg-echo' : 'bg-line2',
                !seat?.connected && 'opacity-40',
              )}
            >
              <span
                className={clsx(
                  'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                  seatFirst ? 'translate-x-6' : 'translate-x-1',
                )}
              />
            </button>
          </div>
          <p className="mt-3 flex items-start gap-2 rounded-lg bg-bubble/60 px-3 py-2 text-2xs text-ink-muted">
            <Lightning size={14} weight="fill" className="mt-px shrink-0 text-ink-muted" />
            <span>
              Worth knowing: this is the same allowance your own Claude Code
              uses. A busy day of Neo turns can rate-limit the seat you were
              planning to work on.
            </span>
          </p>
        </section>

        {/* --- what it actually absorbed ---------------------------------- */}
        {usage && (seatRow || apiRow) && (
          <section className="rounded-card border border-line bg-paper p-5">
            <h3 className="text-[15px] font-medium text-ink">Last 14 days</h3>
            <p className="mt-1 text-[13px] text-ink-muted">
              What your seat absorbed, and what still reached the API key.
            </p>
            <div className="mt-3 grid grid-cols-2 gap-3">
              <div className="rounded-lg border border-line bg-bubble/40 px-3 py-2.5">
                <div className="text-2xs uppercase tracking-wide text-ink-muted">Your seat</div>
                <div className="mt-1 text-[18px] font-medium text-ink">
                  {fmtTokens(seatRow?.input_tokens ?? 0)}
                </div>
                <div className="text-2xs text-ink-muted">
                  input tokens · {seatRow?.turns ?? 0} turns
                </div>
              </div>
              <div className="rounded-lg border border-line bg-bubble/40 px-3 py-2.5">
                <div className="text-2xs uppercase tracking-wide text-ink-muted">Org API key</div>
                <div className="mt-1 text-[18px] font-medium text-ink">
                  ${(apiRow?.cost_usd ?? 0).toFixed(2)}
                </div>
                <div className="text-2xs text-ink-muted">
                  {fmtTokens(apiRow?.input_tokens ?? 0)} input · {apiRow?.turns ?? 0} turns
                </div>
              </div>
            </div>
            {usage.rate_limit_events.length > 0 && (
              <p className="mt-3 text-2xs text-ink-muted">
                {usage.rate_limit_events.length} rate-limit{' '}
                {usage.rate_limit_events.length === 1 ? 'event' : 'events'} — each
                one is a reading of where your seat's included allowance ends.
              </p>
            )}
          </section>
        )}
      </div>
    </div>
  )
}
