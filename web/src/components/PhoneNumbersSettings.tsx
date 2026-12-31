import { useEffect, useState } from 'react'
import { DeviceMobile, CircleNotch, Check, X } from '@phosphor-icons/react'
import { AccentButton } from './ui'
import {
  ApiError, listMyPhoneNumbers, registerMyPhoneNumber, removeMyPhoneNumber, verifyMyPhoneNumber,
} from '../lib/api'
import {
  cleanCode, codeComplete, codeSentCopy, formatPhone, normalizeE164, phoneErrorCopy,
  sendCodeCopy, sortNumbers, type PhoneNumberRow, type VerifyChannel,
} from '../lib/phoneNumbers'

/**
 * "Phone numbers" (PSTN auth slice 2): numbers that sign YOU in
 * when you call your org's line. Add one → we CALL it and read a 6-digit code
 * ("Text me instead" is secondary: SMS is undeliverable to US mobiles until
 * 10DLC) → enter it → the number shows Verified. Unverified numbers authenticate nothing.
 * Server: /api/phone/{numbers,register,verify} (requester's own only).
 */
export function PhoneNumbersSettings() {
  const [rows, setRows] = useState<PhoneNumberRow[] | null>(null)
  const [draft, setDraft] = useState('')
  const [codeFor, setCodeFor] = useState<string | null>(null)
  const [code, setCode] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState('')
  const [sentVia, setSentVia] = useState<VerifyChannel | undefined>(undefined)

  useEffect(() => {
    const ctrl = new AbortController()
    listMyPhoneNumbers(ctrl.signal)
      .then(r => setRows(sortNumbers(r.numbers)))
      .catch(() => setRows([]))
    return () => ctrl.abort()
  }, [])

  const draftCanon = normalizeE164(draft)

  const fail = (e: unknown) => {
    setError(e instanceof ApiError ? phoneErrorCopy(e.code, e.payload) : phoneErrorCopy(undefined))
  }

  const sendCode = async (raw: string, channel: VerifyChannel = 'call') => {
    setError('')
    const canon = normalizeE164(raw)
    if (!canon) {
      setError(phoneErrorCopy('invalid_number'))
      return
    }
    setBusy(`send:${canon}`)
    try {
      const r = await registerMyPhoneNumber(canon, channel)
      setRows(sortNumbers(r.numbers))
      setDraft('')
      if (r.sent) {
        setCodeFor(r.number)
        setCode('')
        setSentVia(r.channel ?? channel)
      }
    } catch (e) {
      fail(e)
    } finally {
      setBusy(null)
    }
  }

  const verify = async () => {
    if (!codeFor || !codeComplete(code)) return
    setError('')
    setBusy(`verify:${codeFor}`)
    try {
      const r = await verifyMyPhoneNumber(codeFor, code)
      setRows(sortNumbers(r.numbers))
      setCodeFor(null)
      setCode('')
    } catch (e) {
      fail(e)
      if (e instanceof ApiError && ['expired', 'too_many_attempts', 'no_code'].includes(e.code || '')) {
        setCode('')
      }
    } finally {
      setBusy(null)
    }
  }

  const remove = async (number: string) => {
    setError('')
    setBusy(`remove:${number}`)
    try {
      const r = await removeMyPhoneNumber(number)
      setRows(sortNumbers(r.numbers))
      if (codeFor === number) setCodeFor(null)
    } catch (e) {
      fail(e)
    } finally {
      setBusy(null)
    }
  }

  if (rows === null) return null

  return (
    <section className="mt-6 rounded-card border border-line bg-paper p-5">
      <h2 className="flex items-center gap-2 text-[15px] font-semibold text-ink">
        <DeviceMobile size={17} weight="duotone" className="text-green" />
        Phone numbers
      </h2>
      <p className="mt-1 text-[13px] text-ink-soft">
        Numbers that sign you in when you call. Only verified numbers count — we call each one
        and read you a 6-digit code first.
      </p>

      {rows.length > 0 && (
        <ul className="mt-3 space-y-1.5">
          {rows.map(r => (
            <li key={r.number} className="rounded-card border border-line px-3 py-2">
              <div className="flex items-center gap-2">
                <span className="text-[13px] font-medium text-ink">{formatPhone(r.number)}</span>
                {r.verified ? (
                  <span className="inline-flex items-center gap-1 rounded-pill bg-green-soft px-2 py-0.5 text-2xs font-medium uppercase text-green-deep">
                    <Check size={10} weight="bold" /> Verified
                  </span>
                ) : (
                  <span className="rounded-pill bg-bubble px-2 py-0.5 text-2xs font-medium uppercase text-ink-muted">
                    Not verified
                  </span>
                )}
                <span className="ml-auto flex items-center gap-1.5">
                  {!r.verified && codeFor !== r.number && (
                    <button
                      type="button"
                      disabled={busy != null}
                      onClick={() => (r.pending ? setCodeFor(r.number) : sendCode(r.number))}
                      className="rounded-pill bg-bubble px-3 py-1 text-2xs font-semibold uppercase tracking-wide text-ink-soft hover:text-ink disabled:opacity-50"
                    >
                      {busy === `send:${r.number}`
                        ? <CircleNotch size={12} className="animate-spin" />
                        : r.pending ? 'Enter code' : 'Call me with the code'}
                    </button>
                  )}
                  <button
                    type="button"
                    aria-label={`Remove ${r.number}`}
                    disabled={busy != null}
                    onClick={() => remove(r.number)}
                    className="rounded-pill p-1 text-ink-muted hover:text-red disabled:opacity-50"
                  >
                    {busy === `remove:${r.number}`
                      ? <CircleNotch size={12} className="animate-spin" />
                      : <X size={12} weight="bold" />}
                  </button>
                </span>
              </div>

              {codeFor === r.number && sentVia && (
                <p className="mt-2 text-2xs text-ink-muted" role="status">{codeSentCopy(r.number, sentVia)}</p>
              )}
              {codeFor === r.number && (
                <div className="mt-2 flex flex-wrap items-center gap-2">
                  <input
                    value={code}
                    onChange={e => setCode(cleanCode(e.target.value))}
                    onKeyDown={e => { if (e.key === 'Enter') verify() }}
                    placeholder="6-digit code"
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    aria-label={`Verification code for ${r.number}`}
                    className="w-32 rounded-pill border border-line bg-canvas px-3 py-1.5 text-[13px] tracking-widest text-ink focus:outline-none"
                  />
                  <AccentButton accent="green" size="xs" uppercase className="px-3"
                    disabled={!codeComplete(code) || busy != null} onClick={verify}>
                    {busy === `verify:${r.number}` ? <CircleNotch size={12} className="animate-spin" /> : 'Verify'}
                  </AccentButton>
                  <button
                    type="button"
                    disabled={busy != null}
                    onClick={() => sendCode(r.number, 'call')}
                    className="text-2xs text-ink-muted underline hover:text-ink disabled:opacity-50"
                  >
                    Call again
                  </button>
                  <button
                    type="button"
                    disabled={busy != null}
                    onClick={() => sendCode(r.number, 'sms')}
                    className="text-2xs text-ink-muted underline hover:text-ink disabled:opacity-50"
                  >
                    Text me instead
                  </button>
                </div>
              )}
            </li>
          ))}
        </ul>
      )}

      <div className="mt-3 flex items-center gap-2">
        <input
          value={draft}
          onChange={e => setDraft(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter' && draft.trim()) sendCode(draft, 'call') }}
          placeholder="+14135550100"
          inputMode="tel"
          aria-label="Add a phone number"
          className="w-52 rounded-pill border border-line bg-canvas px-3 py-1.5 text-[13px] text-ink focus:outline-none"
        />
        <AccentButton uppercase disabled={!draft.trim() || busy != null} onClick={() => sendCode(draft, 'call')}>
          {busy?.startsWith('send:') && draft ? <CircleNotch size={14} className="animate-spin" /> : 'Call me with the code'}
        </AccentButton>
        <button
          type="button"
          disabled={!draft.trim() || busy != null}
          onClick={() => sendCode(draft, 'sms')}
          className="text-2xs text-ink-muted underline hover:text-ink disabled:opacity-50"
        >
          Text me instead
        </button>
      </div>
      <p className="mt-1 text-2xs text-ink-muted">
        {draftCanon
          ? sendCodeCopy(draftCanon, 'call')
          : 'Full number with country code (E.164), e.g. +1 for the US.'}
      </p>

      {error && <p className="mt-2 text-2xs text-red" role="alert">{error}</p>}
    </section>
  )
}
