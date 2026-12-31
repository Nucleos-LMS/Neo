import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import clsx from 'clsx'
import { ArrowUpRight, CheckCircle, CopySimple, Keyboard, LockSimple } from '@phosphor-icons/react'
import type { DraftMeta } from '../../lib/api'
import { listVault } from '../../lib/api'
import { useVaultOtp } from '../../hooks/useVaultOtp'
import { requestTypeCode } from '../../lib/vaultCodeBus'

/**
 * A VAULT AUTHENTICATOR CODE, AS A CARD IN THE THREAD.
 *
 * A link to the vault page was the wrong answer: every card lives in a thread and pins
 * to the dock from there.
 *
 * The meta carries a POINTER (the vault entry id) and nothing else. The code
 * is fetched live from GET /api/vault/{id}/otp against the VIEWER's session —
 * owner-only, so anyone else the thread is shared with sees a refusal, never a
 * code — and refetched as it rolls. The seed never reaches the browser. The
 * entry's label is read from the viewer's own vault list for the same reason.
 */
export function OtpCard({ meta }: { meta: DraftMeta | undefined }) {
  const entryId = String((meta?.vault_id as string | number | undefined) ?? '').trim()
  const note = typeof meta?.note === 'string' ? meta.note.trim() : ''
  const [label, setLabel] = useState<string | null>(null)
  const { code, period, left, error, denied } = useVaultOtp(entryId)
  const [copied, setCopied] = useState(false)
  const [typing, setTyping] = useState(false)
  const [typed, setTyped] = useState<{ ok: boolean; note: string } | null>(null)

  useEffect(() => {
    if (!entryId) return
    let alive = true
    listVault()
      .then(r => {
        const e = r.entries.find(x => String(x.id) === entryId)
        if (alive && e) setLabel(e.label)
      })
      .catch(() => { /* label is cosmetic; the code row reports access */ })
    return () => { alive = false }
  }, [entryId])

  if (!entryId) return null

  const title = label
    || (typeof meta?.title === 'string' && meta.title.trim()) || 'Authenticator code'
  const grouped = code ? code.replace(/(\d{3})(?=\d)/g, '$1 ') : null
  const frac = period > 0 ? Math.max(0, Math.min(1, left / period)) : 0
  const R = 9
  const C = 2 * Math.PI * R

  async function copy() {
    if (!code) return
    try {
      await navigator.clipboard.writeText(code)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    } catch { /* clipboard blocked — the code is on screen to type */ }
  }

  // FUNCTIONAL, not a readout: the card types
  // the code into the open browser through the SAME path as the browser's
  // key button (lib/vaultCodeBus.ts → BrowserPane / the pop-out window).
  async function typeIntoBrowser() {
    if (typing) return
    setTyping(true)
    setTyped(null)
    try {
      const a = await requestTypeCode(entryId)
      setTyped({ ok: a.ok, note: a.note || (a.ok ? 'Typed into the browser.' : "Couldn't type it.") })
    } finally {
      setTyping(false)
    }
  }

  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label={`One-time code ${title}`}
        className="ml-12 max-w-[40rem] overflow-hidden rounded-card border border-line bg-paper shadow-soft"
      >
        <Link
          to={`/settings/vault/${encodeURIComponent(entryId)}`}
          className="flex items-center gap-2 border-b border-line px-4 py-2.5 transition-colors hover:bg-bubble/60"
        >
          <LockSimple size={14} className="shrink-0 text-ink-muted" />
          <span className="min-w-0 flex-1 truncate text-xs font-medium text-ink">{title}</span>
          <span className="shrink-0 text-2xs text-ink-muted">One-time code</span>
          <ArrowUpRight size={14} className="shrink-0 text-ink-muted" />
        </Link>

        {note ? (
          <p className="border-b border-line bg-bubble/40 px-4 py-2 text-2xs text-ink-soft">{note}</p>
        ) : null}

        <div className="px-4 py-3">
          {error ? (
            <p className="text-2xs text-ink-muted" data-testid="otp-card-error">
              {denied ? 'This code is only shown to the vault entry’s owner.' : error}
            </p>
          ) : (
            <div className="flex items-center gap-3">
              <span
                data-testid="otp-card-code"
                className={clsx(
                  'font-mono text-[26px] font-semibold tracking-[0.14em]',
                  code && left <= 5 ? 'text-red-deep' : 'text-ink',
                )}
              >
                {grouped ?? '··· ···'}
              </span>
              {code && (
                <span className="flex items-center gap-1 text-2xs tabular-nums text-ink-muted">
                  <svg width="22" height="22" viewBox="0 0 22 22" aria-hidden="true">
                    <circle cx="11" cy="11" r={R} fill="none" stroke="currentColor" strokeOpacity="0.2" strokeWidth="2" />
                    <circle
                      cx="11" cy="11" r={R} fill="none" stroke="currentColor" strokeWidth="2"
                      strokeLinecap="round"
                      strokeDasharray={C}
                      strokeDashoffset={C * (1 - frac)}
                      transform="rotate(-90 11 11)"
                      style={{ transition: 'stroke-dashoffset 1s linear' }}
                    />
                  </svg>
                  {left}s
                </span>
              )}
              <button
                type="button"
                onClick={() => void typeIntoBrowser()}
                disabled={!code || typing}
                data-testid="otp-card-type"
                title="Type this code into the browser you have open"
                className="ml-auto inline-flex items-center gap-1 rounded-pill bg-blue px-3 py-1.5 text-2xs font-medium text-on-blue hover:opacity-90 disabled:opacity-50"
              >
                <Keyboard size={12} />
                {typing ? 'Typing…' : 'Type code'}
              </button>
              <button
                type="button"
                onClick={copy}
                disabled={!code}
                className="inline-flex items-center gap-1 rounded-pill border border-line px-3 py-1.5 text-2xs text-ink-soft hover:bg-bubble/60 disabled:opacity-50"
              >
                {copied ? <CheckCircle size={12} className="text-green" /> : <CopySimple size={12} />}
                {copied ? 'Copied' : 'Copy'}
              </button>
            </div>
          )}
          {typed && (
            <p
              data-testid="otp-card-type-result"
              className={clsx('mt-2 text-2xs', typed.ok ? 'text-green' : 'text-ink-muted')}
            >
              {typed.note}
            </p>
          )}
        </div>
      </article>
    </div>
  )
}
