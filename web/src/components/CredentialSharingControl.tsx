import { useState } from 'react'
import clsx from 'clsx'
import { Question, X } from '@phosphor-icons/react'
import {
  requestBorrow, setConnectionSharing, type SharingAccess, type SharingPolicy,
} from '../lib/api'
import { BorrowApprovals } from './BorrowApprovals'

/**
 * Who may act through THIS SIGN-IN. Not who can see the app.
 *
 * The control used to be labelled just "Sharing" ("Does
 * 'sharing' in this UI mean credential sharing? If so, say so"). It sits
 * beside an app-visibility control that is also called sharing, and the two
 * mean opposite things:
 *
 *   app visibility  → a teammate can use the tool AS THEMSELVES
 *   this control    → a teammate can act AS YOU
 *
 * Getting those confused is how an account leaks, so the label now says which
 * one it is and the "?" explains all three settings in plain terms.
 *
 * Only somebody the server lets change it gets the control; everybody else sees
 * where they stand and, under "Ask me first", a way to ask. A choice shows once
 * the server has taken it, never before.
 *
 * The explainer is INLINE and non-modal, not an overlay: a panel that blocks
 * the page to explain a setting is worse than the ambiguity it fixes.
 */

const OPTIONS: { id: SharingPolicy; label: string; short: string; long: string }[] = [
  {
    id: 'personal',
    label: 'Only me',
    short: 'Nobody else can act through your sign-in.',
    long: 'Your sign-in is yours alone. If a teammate asks Neo to do '
        + 'something here, Neo tells them to connect their own account '
        + 'instead of quietly using yours. Choosing this also ends every yes '
        + 'you gave before.',
  },
  {
    id: 'approve',
    label: 'Ask me first',
    short: 'Each person waits for your yes.',
    long: 'A teammate asks, and you see who it is and what for. Until you '
        + 'say yes they cannot use it. Your yes covers that one person and '
        + 'lasts until you take it back here. This is the default.',
  },
  {
    id: 'org',
    label: 'Anyone in my org',
    short: 'Teammates act through your sign-in without asking.',
    long: 'Anyone in your org can act through this sign-in with no prompt. '
        + 'Right for a tool with a single shared seat that the whole team is '
        + 'meant to use. Actions will be attributed to this account, not to '
        + 'the person who asked — so use it where that is genuinely fine.',
  },
]

type Props = {
  slug: string
  label: string
  value: SharingPolicy
  /** From the server; absent = nothing here for this viewer. */
  access?: SharingAccess
  /** The server's answer is in: the page may want to read again. */
  onChanged: (next?: SharingPolicy) => void
}

export function CredentialSharingControl(props: Props) {
  if (!props.access) return null
  return props.access.can_change ? <OwnerControl {...props} /> : <MemberView {...props} />
}

const why = (e: unknown) => (e instanceof Error && e.message) || 'That did not go through.'

function MemberView({ slug, label, access, onChanged }: Props) {
  const [reason, setReason] = useState('')
  const [asking, setAsking] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  // What was on screen when they asked. Only until the server is read again:
  // it knows when the owner has answered.
  const [sentFor, setSentFor] = useState<SharingAccess | null>(null)
  const owner = access?.owner || 'its owner'
  const state = sentFor && sentFor === access ? 'asked' : access?.state
  const canAsk = state === 'ask' || state === 'declined'
  const text = {
    open: `Your whole team can use the shared ${label} sign-in.`,
    approved: `${owner} said yes: you can use the shared ${label} sign-in.`,
    asked: `You asked to use the shared ${label} sign-in. Waiting for ${owner}.`,
    declined: `${owner} said no to your last request for the shared ${label} sign-in.`,
    ask: `The shared ${label} sign-in needs a yes from ${owner} before you can use it.`,
    closed: `The owner keeps the shared ${label} sign-in to themselves.`,
  }[state ?? 'closed']

  async function ask() {
    setBusy(true)
    setErr(null)
    try {
      await requestBorrow(slug, reason.trim())
      setSentFor(access ?? null)
      setAsking(false)
      onChanged()
    } catch (e) {
      setErr(why(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex flex-col gap-2" data-testid="shared-sign-in">
      <span className="text-2xs font-medium uppercase tracking-wide text-ink-muted">
        Shared sign-in
      </span>
      <p className="text-[13px] leading-relaxed text-ink [overflow-wrap:anywhere]" role="status">{text}</p>
      {canAsk && !asking && (
        <button
          type="button"
          onClick={() => setAsking(true)}
          className="min-h-9 self-start rounded-pill border border-line px-3 py-1.5 text-[13px] font-medium text-ink transition hover:bg-bubble"
        >
          {state === 'declined' ? 'Ask again' : 'Ask to use it'}
        </button>
      )}
      {canAsk && asking && (
        <form
          className="flex flex-col gap-2 sm:flex-row"
          onSubmit={e => { e.preventDefault(); if (!busy) void ask() }}
        >
          <input
            autoFocus
            value={reason}
            maxLength={300}
            onChange={e => setReason(e.target.value)}
            aria-label="What do you need it for?"
            placeholder="What do you need it for?"
            className="min-h-9 min-w-0 flex-1 rounded-card border border-line bg-canvas px-3 py-1.5 text-base text-ink sm:text-[13px]"
          />
          <span className="flex gap-2">
            <button type="submit" disabled={busy}
              className="min-h-9 rounded-pill bg-ink px-3 py-1.5 text-[13px] font-medium text-canvas transition hover:opacity-90 disabled:opacity-50">
              {busy ? 'Sending…' : 'Send request'}
            </button>
            <button type="button" disabled={busy} onClick={() => setAsking(false)}
              className="min-h-9 rounded-pill px-3 py-1.5 text-[13px] font-medium text-ink-muted hover:text-ink">
              Cancel
            </button>
          </span>
        </form>
      )}
      {err && <p role="alert" className="text-[12px] text-red-500">{err}</p>}
    </div>
  )
}

function OwnerControl({ slug, value, onChanged }: Props) {
  const [helpOpen, setHelpOpen] = useState(false)
  // Set when a running app could not be made to let go of the sign-in.
  const [warning, setWarning] = useState('')
  const [saving, setSaving] = useState<SharingPolicy | null>(null)
  const [err, setErr] = useState<string | null>(null)

  async function choose(next: SharingPolicy) {
    if (next === value || saving) return
    setSaving(next)
    setErr(null)
    setWarning('')
    try {
      const r = await setConnectionSharing(slug, next)
      setWarning(r.warning ?? '')
      onChanged(next)
    } catch (e) {
      setErr(why(e))
    } finally {
      setSaving(null)
    }
  }

  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-2xs font-medium uppercase tracking-wide text-ink-muted">
          Who can use this sign-in
        </span>
        <button
          type="button"
          aria-label="What do these mean?"
          aria-expanded={helpOpen}
          onClick={() => setHelpOpen(o => !o)}
          className={clsx(
            'inline-flex size-4 items-center justify-center rounded-full border text-[9px] transition-colors',
            helpOpen
              ? 'border-echo-deep bg-echo-deep text-on-echo-deep'
              : 'border-line text-ink-muted hover:border-ink hover:text-ink',
          )}
        >
          <Question size={10} weight="bold" />
        </button>
        <span className="inline-flex overflow-hidden rounded-pill border border-line">
          {OPTIONS.map(opt => (
            <button
              key={opt.id}
              type="button"
              title={opt.short}
              aria-pressed={value === opt.id}
              disabled={saving !== null}
              onClick={() => void choose(opt.id)}
              className={clsx(
                'border-l border-line px-2.5 py-1 text-2xs font-medium transition-colors first:border-l-0',
                value === opt.id ? 'bg-bubble text-ink' : 'text-ink-muted hover:text-ink',
              )}
            >
              {saving === opt.id ? 'Saving…' : opt.label}
            </button>
          ))}
        </span>
      </div>

      {warning && <p role="alert" className="text-2xs text-red">{warning}</p>}
      {err && <p role="alert" className="text-[12px] text-red-500">{err}</p>}

      {helpOpen && (
        <div className="relative flex flex-col gap-2 rounded-card border border-line bg-canvas px-3 py-2.5">
          <button
            type="button"
            aria-label="Close"
            onClick={() => setHelpOpen(false)}
            className="absolute right-2 top-2 text-ink-muted hover:text-ink"
          >
            <X size={11} weight="bold" />
          </button>
          <p className="pr-5 text-2xs leading-relaxed text-ink-soft">
            This is about <b>your saved sign-in</b> — whether someone else can
            have Neo act <b>as you</b> here. It is a different question from
            who can <b>see</b> the app: a teammate the app is shared with can
            always connect their own account instead.
          </p>
          <ul className="flex flex-col gap-1.5">
            {OPTIONS.map(opt => (
              <li key={opt.id} className="text-2xs leading-relaxed text-ink-soft">
                <span className="font-semibold text-ink">{opt.label}</span>
                {' — '}
                {opt.long}
              </li>
            ))}
          </ul>
        </div>
      )}
      {/* Who asked and who has a yes; empty = nothing. Read again after a change. */}
      <BorrowApprovals key={value} slug={slug} />
    </div>
  )
}
