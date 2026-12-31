import { useEffect, useState } from 'react'
import { ChatCircleText, CircleNotch, Check, X } from '@phosphor-icons/react'
import { AccentButton } from './ui'
import { ApiError, getSmsStatus, turnOnSms, type SmsQuote, type SmsState, type SmsStatus } from '../lib/api'

/**
 * "Text messaging": Text Neo over Twilio, turned on with ONE tap.
 * The tap checks Twilio, builds the A2P 10DLC registration from org facts,
 * and files the exact fee quote as a decision card for the super admin.
 * Nothing is created or charged at Twilio until that card is approved.
 * Server: /api/sms/{status,turn-on} (neo/domain/sms_setup.py).
 */
const STEPS: { state: SmsState; label: string }[] = [
  { state: 'connected', label: 'Connected' },
  { state: 'awaiting_approval', label: 'Approval' },
  { state: 'submitted', label: 'Carrier review' },
  { state: 'live', label: 'Live' },
]

function stepIndex(s: SmsState): number {
  switch (s) {
    case 'not_connected': return -1
    case 'connected': case 'needs_registration': return 0
    case 'awaiting_approval': return 1
    case 'submitting': case 'submitted': case 'rejected': return 2
    case 'live': return 3
  }
}

const HEADLINE: Record<SmsState, string> = {
  not_connected: 'Twilio is not connected',
  connected: 'Ready to turn on',
  needs_registration: 'A few details are needed',
  awaiting_approval: 'Waiting for the charge approval',
  submitting: 'Submitting to Twilio',
  submitted: 'Pending carrier review',
  live: 'Live: verified numbers can text Neo',
  rejected: 'Rejected by the carriers',
}

function money(usd: number): string {
  return usd >= 0.1 ? `$${usd.toFixed(2)}` : `$${usd.toFixed(4)}`
}

function FeeTable({ quote }: { quote: SmsQuote }) {
  const rows = [
    ...quote.one_time.map((f) => ({ ...f, unit: 'one-time' })),
    ...quote.monthly.map((f) => ({ ...f, unit: '/month' })),
    ...quote.usage.map((f) => ({ ...f, unit: 'each' })),
  ]
  return (
    <div className="mt-3 rounded-card border border-line bg-canvas p-3">
      <table className="w-full text-[13px]">
        <tbody>
          {rows.map((f) => (
            <tr key={f.id} className="align-top">
              <td className="py-0.5 pr-3 text-ink">{f.label}</td>
              <td className="whitespace-nowrap py-0.5 text-right font-medium text-ink">{money(f.usd)}</td>
              <td className="whitespace-nowrap py-0.5 pl-2 text-ink-soft">{f.unit}</td>
            </tr>
          ))}
          <tr className="border-t border-line">
            <td className="pt-1.5 font-semibold text-ink">Total</td>
            <td colSpan={2} className="pt-1.5 text-right font-semibold text-ink">
              {money(quote.one_time_total)} one-time + {money(quote.monthly_total)}/month
            </td>
          </tr>
        </tbody>
      </table>
      <p className="mt-2 text-2xs text-ink-soft">{quote.not_charged}</p>
      <p className="mt-1 text-2xs text-ink-soft">
        {quote.source}, read {quote.read_on}.{' '}
        {quote.sources.map((u, i) => (
          <a key={u} href={u} target="_blank" rel="noreferrer" className="underline">source {i + 1}</a>
        )).reduce<React.ReactNode[]>((acc, a, i) => (i ? [...acc, ' · ', a] : [a]), [])}
      </p>
    </div>
  )
}

export function TextMessagingSettings() {
  const [st, setSt] = useState<SmsStatus | null>(null)
  const [fields, setFields] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    const ctrl = new AbortController()
    getSmsStatus(ctrl.signal).then(setSt).catch((e) => {
      if (!ctrl.signal.aborted) setError(e instanceof Error ? e.message : String(e))
    })
    return () => ctrl.abort()
  }, [])

  async function turnOn() {
    setBusy(true); setError('')
    try {
      const filled = Object.fromEntries(Object.entries(fields).filter(([, v]) => v.trim()))
      setSt(await turnOnSms(Object.keys(filled).length ? filled : undefined))
      setFields({})
    } catch (e) {
      if (e instanceof ApiError && e.code === 'not_connected') {
        setSt((prev) => (prev ? { ...prev, state: 'not_connected', connection_error: e.message } : prev))
      }
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  if (!st) {
    return (
      <section className="mt-6 rounded-card border border-line bg-paper p-5">
        <h2 className="flex items-center gap-2 text-[15px] font-semibold text-ink">
          <ChatCircleText size={18} className="text-green" /> Text messaging
        </h2>
        <p className="mt-2 text-[13px] text-ink-soft">
          {error || <><CircleNotch size={14} className="inline animate-spin" /> Checking Twilio…</>}
        </p>
      </section>
    )
  }

  const idx = stepIndex(st.state)
  const manage = !!st.can_manage
  const canTap = manage && ['connected', 'needs_registration', 'rejected', 'not_connected'].includes(st.state)
  const pillTone = st.state === 'live' ? 'bg-green-soft text-green-deep'
    : st.state === 'rejected' || st.state === 'not_connected' ? 'bg-orange-soft text-red-deep'
      : 'bg-sand-soft text-amber-deep'

  return (
    <section className="mt-6 rounded-card border border-line bg-paper p-5" data-testid="sms-settings">
      <h2 className="flex items-center gap-2 text-[15px] font-semibold text-ink">
        <ChatCircleText size={18} className="text-green" /> Text messaging
        <span className={`ml-auto rounded-pill px-2 py-0.5 text-2xs font-medium ${pillTone}`}>
          {HEADLINE[st.state]}
        </span>
      </h2>
      <p className="mt-1 text-[13px] text-ink-soft">
        Text Neo at <span className="font-medium text-ink">{st.number || 'your org number'}</span> from a
        number you verified above. Each text becomes a task in your own SMS thread, and Neo texts the reply back.
      </p>

      <ol className="mt-4 flex items-center gap-2">
        {STEPS.map((s, i) => {
          const done = idx > i || st.state === 'live'
          const here = idx === i && st.state !== 'live'
          const bad = here && st.state === 'rejected'
          return (
            <li key={s.state} className="flex flex-1 items-center gap-2">
              <span className={`flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-2xs ${
                bad ? 'bg-red text-on-red' : done ? 'bg-green text-on-green'
                  : here ? 'border-2 border-green text-green' : 'border border-line text-ink-soft'}`}>
                {bad ? <X size={11} weight="bold" /> : done ? <Check size={11} weight="bold" /> : i + 1}
              </span>
              <span className={`text-[12px] ${here || done ? 'text-ink' : 'text-ink-soft'}`}>{s.label}</span>
              {i < STEPS.length - 1 && <span className="h-px flex-1 bg-line" />}
            </li>
          )
        })}
      </ol>

      {st.state === 'not_connected' && (
        <p className="mt-3 text-[13px] text-ink-soft">
          {st.connection_error || 'Neo could not reach Twilio with the saved account.'} Connect Twilio under
          Settings → Connections, then tap Turn on again.
        </p>
      )}

      {st.state === 'needs_registration' && manage && (st.missing?.length ?? 0) > 0 && (
        <div className="mt-3 space-y-2">
          <p className="text-[13px] text-ink-soft">
            The carrier registration needs these. Neo never guesses them.
          </p>
          {st.missing!.map((m) => (
            <label key={m.key} className="flex items-center gap-2 text-[13px] text-ink">
              <span className="w-48 shrink-0">{m.label}</span>
              <input
                value={fields[m.key] ?? ''}
                onChange={(e) => setFields({ ...fields, [m.key]: e.target.value })}
                placeholder={m.key === 'sms_ein' ? '12-3456789' : ''}
                className="flex-1 rounded-pill border border-line bg-canvas px-3 py-1.5 text-[13px]"
              />
            </label>
          ))}
        </div>
      )}

      {st.quote && ['connected', 'needs_registration', 'awaiting_approval', 'rejected'].includes(st.state) && (
        <>
          <p className="mt-4 text-[13px] font-medium text-ink">
            {st.state === 'awaiting_approval' ? 'Charges in the approval card' : 'What turning it on costs'}
          </p>
          <FeeTable quote={st.quote} />
        </>
      )}

      {st.state === 'awaiting_approval' && (
        <p className="mt-3 text-[13px] text-ink-soft">
          An approval card with exactly these charges is with the super admin. Nothing is created or charged at
          Twilio until it is approved.
        </p>
      )}

      {(st.state === 'submitted' || st.state === 'submitting') && (
        <p className="mt-3 text-[13px] text-ink-soft">
          Twilio brand status: <span className="font-medium text-ink">{st.brand_status || 'pending'}</span>
          {' · '}campaign: <span className="font-medium text-ink">{st.campaign_status || 'not yet submitted'}</span>.
          Carrier review usually takes a few days; you'll get a notification when it's live or rejected.
        </p>
      )}

      {st.state === 'rejected' && (
        <p className="mt-3 text-[13px] text-red-deep">
          {st.reason || 'The registration was rejected.'} Fix what it names and tap Turn on to send a fresh quote.
        </p>
      )}

      {st.state === 'live' && (
        <p className="mt-3 text-[13px] text-ink-soft">Replies go out by text. Text STOP to opt out at any time.</p>
      )}

      {st.error && st.state !== 'rejected' && <p className="mt-2 text-[13px] text-red-deep">{st.error}</p>}
      {error && <p className="mt-2 text-[13px] text-red-deep">{error}</p>}

      {canTap && (
        <div className="mt-4">
          <AccentButton accent="green" size="xs" uppercase className="px-4" onClick={turnOn} disabled={busy}>
            {busy ? <CircleNotch size={14} className="animate-spin" /> : 'Turn on'}
          </AccentButton>
          <span className="ml-3 text-2xs text-ink-soft">Asks for one approval of the charges above. Nothing is spent before it.</span>
        </div>
      )}
      {!manage && st.state !== 'live' && (
        <p className="mt-3 text-2xs text-ink-soft">A super admin turns this on.</p>
      )}
    </section>
  )
}
