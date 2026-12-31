import { useEffect, useState } from 'react'
import { Phone, CircleNotch, Check, X, Plus } from '@phosphor-icons/react'
import clsx from 'clsx'
import { AccentButton } from './ui'
import {
  getPhone, patchPhone, searchPhoneNumbers, claimPhoneNumber, type PhoneConfig,
} from '../lib/api'

/**
 * Phone connection card: each user can claim their own
 * Neo phone number (Twilio inventory, area-code search → one-tap claim with
 * an explicit cost note), set the primary number Neo calls THEM at, and
 * gate who may call in. Enforced server-side in the voice gateway.
 */
export function PhoneSettings() {
  const [cfg, setCfg] = useState<PhoneConfig | null>(null)
  const [area, setArea] = useState('')
  const [candidates, setCandidates] = useState<{ number: string; friendly: string; locality: string; region: string }[]>([])
  const [searching, setSearching] = useState(false)
  const [claiming, setClaiming] = useState<string | null>(null)
  const [callback, setCallback] = useState('')
  const [callerDraft, setCallerDraft] = useState('')
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    const ctrl = new AbortController()
    getPhone(ctrl.signal)
      .then(c => {
        setCfg(c)
        setCallback(c.callback_number || '')
      })
      .catch(() => {})
    return () => ctrl.abort()
  }, [])

  const save = async (patch: Parameters<typeof patchPhone>[0]) => {
    setError('')
    try {
      const r = await patchPhone(patch)
      setCfg(r.phone)
      setSaved(true)
      window.setTimeout(() => setSaved(false), 1500)
    } catch {
      setError('Could not save.')
    }
  }

  const search = async () => {
    if (!/^\d{3}$/.test(area)) { setError('Area code is 3 digits.'); return }
    setError('')
    setSearching(true)
    try {
      const r = await searchPhoneNumbers(area)
      setCandidates(r.numbers || [])
      if (!(r.numbers || []).length) setError('No numbers available in that area code.')
    } catch {
      setError('Number search failed.')
    } finally {
      setSearching(false)
    }
  }

  const claim = async (number: string) => {
    if (!window.confirm(`Claim ${number} as your Neo number?\n\nThis purchases the number on the org Twilio account (~$1.15/month).`)) return
    setClaiming(number)
    setError('')
    try {
      const r = await claimPhoneNumber(number)
      if (r.ok) {
        setCfg(prev => ({ ...(prev ?? { allowed_callers: [] }), echo_number: r.echo_number }))
        setCandidates([])
      } else setError('Claim failed.')
    } catch {
      setError('Claim failed.')
    } finally {
      setClaiming(null)
    }
  }

  if (!cfg) return null

  return (
    <section className="mt-6 rounded-card border border-line bg-paper p-5">
      <h2 className="flex items-center gap-2 text-[15px] font-semibold text-ink">
        <Phone size={17} weight="duotone" className="text-green" />
        Phone
        {saved && <Check size={14} weight="bold" className="text-green" />}
      </h2>
      <p className="mt-1 text-[13px] text-ink-soft">
        Your own number for calling Neo — and how Neo reaches you.
      </p>

      {/* Neo number: claimed state or the picker */}
      <div className="mt-4">
        <p className="text-2xs font-medium uppercase tracking-wide text-ink-muted">Your Neo number</p>
        {cfg.echo_number ? (
          <p className="mt-1 text-[15px] font-medium text-ink">
            {cfg.echo_number}
            <span className="ml-2 rounded-pill bg-green-soft px-2 py-0.5 text-2xs font-medium uppercase text-green-deep">Active</span>
          </p>
        ) : (
          <div className="mt-1.5">
            <div className="flex items-center gap-2">
              <input
                value={area}
                onChange={e => setArea(e.target.value.replace(/\D/g, '').slice(0, 3))}
                placeholder="Area code (e.g. 831)"
                inputMode="numeric"
                className="w-40 rounded-pill border border-line bg-canvas px-3 py-1.5 text-[13px] text-ink focus:outline-none"
              />
              <AccentButton uppercase onClick={search}
                disabled={searching}>
                {searching ? <CircleNotch size={14} className="animate-spin" /> : 'Find numbers'}
              </AccentButton>
            </div>
            {candidates.length > 0 && (
              <ul className="mt-2 space-y-1">
                {candidates.map(c => (
                  <li key={c.number} className="flex items-center gap-2 rounded-card border border-line px-3 py-1.5">
                    <span className="text-[13px] font-medium text-ink">{c.friendly || c.number}</span>
                    <span className="text-2xs text-ink-muted">{[c.locality, c.region].filter(Boolean).join(', ')}</span>
                    <AccentButton accent="green" size="xs" uppercase className="ml-auto px-3" disabled={claiming != null}
                      onClick={() => claim(c.number)}>
                      {claiming === c.number ? <CircleNotch size={12} className="animate-spin" /> : 'Claim'}
                    </AccentButton>
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
      </div>

      {/* Callback number */}
      <div className="mt-4">
        <p className="text-2xs font-medium uppercase tracking-wide text-ink-muted">Neo calls you at</p>
        <div className="mt-1.5 flex items-center gap-2">
          <input
            value={callback}
            onChange={e => setCallback(e.target.value)}
            placeholder="+1 555 555 5555"
            inputMode="tel"
            className="w-52 rounded-pill border border-line bg-canvas px-3 py-1.5 text-[13px] text-ink focus:outline-none"
          />
          <button
            type="button"
            onClick={() => save({ callback_number: callback })}
            className="rounded-pill bg-bubble px-3 py-1.5 text-2xs font-semibold uppercase tracking-wide text-ink-soft hover:text-ink"
          >
            Save
          </button>
        </div>
        <p className="mt-1 text-2xs text-ink-muted">Where Neo calls you back. Calling in from it signs you in only once it’s verified under Phone numbers.</p>
      </div>

      {/* Allowed callers */}
      <div className="mt-4">
        <p className="text-2xs font-medium uppercase tracking-wide text-ink-muted">Who can call your Neo number</p>
        <p className="mt-0.5 text-2xs text-ink-muted">Empty = anyone reaches the guest flow; listed numbers connect straight through.</p>
        <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
          {(cfg.allowed_callers || []).map(n => (
            <span key={n} className="inline-flex items-center gap-1.5 rounded-pill border border-line px-2.5 py-1 text-2xs text-ink">
              {n}
              <button
                type="button"
                aria-label={`Remove ${n}`}
                onClick={() => save({ allowed_callers: (cfg.allowed_callers || []).filter(x => x !== n) })}
                className="rounded-pill p-0.5 text-ink-muted hover:text-red"
              >
                <X size={9} weight="bold" />
              </button>
            </span>
          ))}
          <input
            value={callerDraft}
            onChange={e => setCallerDraft(e.target.value)}
            onKeyDown={e => {
              if (e.key === 'Enter' && callerDraft.trim()) {
                save({ allowed_callers: [...(cfg.allowed_callers || []), callerDraft.trim()] })
                setCallerDraft('')
              }
            }}
            placeholder="+1…"
            inputMode="tel"
            className={clsx('w-32 rounded-pill border border-dashed border-line bg-transparent px-2.5 py-1 text-2xs text-ink focus:outline-none')}
          />
          <Plus size={11} weight="bold" className="text-ink-muted" />
        </div>
      </div>

      {error && <p className="mt-2 text-2xs text-red">{error}</p>}
    </section>
  )
}
