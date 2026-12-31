import { useCallback, useEffect, useRef, useState } from 'react'
import { startPoll, type PollHandle } from '../../lib/poll'
import { Plus, X, UsersThree, UserPlus } from '@phosphor-icons/react'
import { Avatar } from '../Avatar'
import { ContactChip } from '../ContactPopover'
import { ContactPillInput } from '../ContactPillInput'
import { HeaderPopover, usePopoverAnchor } from '../HeaderPopover'
import { PARTICIPANTS_CHANGED_EVENT, announceParticipantsChanged, personFromName } from '../../lib/live'
import {
  getParticipants, addParticipant, removeParticipant, inviteToOrg, revokeGuestLink,
  type Participant,
} from '../../lib/api'

/** Backstop re-read for shares made outside this tab (an email reply that
 *  pulls someone onto the thread, a share approved on another device). */
const PARTICIPANTS_POLL_MS = 60_000

/** Non-owner chips shown inline before the rest collapse into a "+N" pill
 *  (a long share list wrapped the header to 2-3 rows — it
 *  should collapse to one number you tap to expand, not partially list
 *  people inline). 0: at 390px even 2 inline name+avatar chips alongside the
 *  owner chip and ConnectedChannels routinely ran past the screen edge with
 *  no visible "+N" at all — same wrap bug, just invisible instead of ugly.
 *  Owner + a single "+N" for everyone else always fits. */
const VISIBLE_MAX = 0

/** "avery.lane@…" -> "Avery Lane", for people with no name on file. */
const labelFromEmail = (email: string) =>
  email.split('@')[0]
    .split(/[._-]+/)
    .filter(Boolean)
    .map(w => w.charAt(0).toUpperCase() + w.slice(1))
    .join(' ')

/**
 * Who's on this task (the owner's multiplayer model): the owner plus
 * participants — auto-populated from the email chain for email-channel
 * threads, editable here. Renders as compact avatar chips in the task
 * header's glass bar; participants can be removed, new ones added by email.
 */
export function ParticipantsRow({ taskNumber }: { taskNumber: number | string }) {
  const [owner, setOwner] = useState<string>('')
  const [ownerName, setOwnerName] = useState('')
  const [people, setPeople] = useState<Participant[]>([])
  const [adding, setAdding] = useState(false)
  const [draft, setDraft] = useState('')
  const [loaded, setLoaded] = useState(false)
  const [orgPrompt, setOrgPrompt] = useState<{ email: string; role: 'member' | 'guest' } | null>(null)
  const [orgBusy, setOrgBusy] = useState(false)
  const [overflowOpen, setOverflowOpen] = useState(false)
  const [popAdding, setPopAdding] = useState(false)
  const { btnRef: overflowBtnRef, rect: overflowRect } = usePopoverAnchor(overflowOpen)
  const acceptOrgPrompt = async () => {
    if (!orgPrompt) return
    setOrgBusy(true)
    try {
      await inviteToOrg(orgPrompt.email, orgPrompt.role)
      setOrgPrompt(null)
    } catch {
      // Leave the prompt up; the Org page is the fallback path.
    } finally {
      setOrgBusy(false)
    }
  }

  // Who's on the thread is SERVER state, and it changes without this
  // component remounting: approving a share card adds the person (and mails
  // them the link) from inside the open thread, and the email/Slack/Teams
  // channels auto-share a thread when a new address joins the chain. Fetching
  // once at mount meant the chips showed a pre-share list until the thread was
  // reopened — the UI disagreeing with the server about who can read it.
  // So: re-read on an announcement, on returning to the
  // tab, and on a slow tick for the out-of-app paths that can't announce.
  const liveRef = useRef(true)
  useEffect(() => {
    liveRef.current = true
    return () => { liveRef.current = false }
  }, [])

  const refresh = useCallback((signal?: AbortSignal) =>
    getParticipants(taskNumber, signal)
      .then(r => {
        if (!liveRef.current || signal?.aborted) return
        setOwner(r.owner || '')
        setOwnerName(r.owner_name || '')
        setPeople(r.participants || [])
        setLoaded(true)
      })
      .catch(() => {
        // Keep the last-known chips; the next trigger corrects a transient miss.
      }), [taskNumber])

  // One poller (startPoll: never overlapping, bounded, capped
  // page-wide) does the mount read and the slow tick; an announcement or a
  // return to the tab kicks it instead of firing a second request.
  const pollRef = useRef<PollHandle | null>(null)
  useEffect(() => {
    const h = startPoll(
      signal => (document.visibilityState === 'visible' ? refresh(signal) : undefined),
      { intervalMs: PARTICIPANTS_POLL_MS },
    )
    pollRef.current = h
    const mine = (e: Event) => {
      const n = (e as CustomEvent<{ taskNumber?: string }>).detail?.taskNumber
      // No task on the event = "something shared, refresh anyway".
      return n == null || n === String(taskNumber)
    }
    const onChanged = (e: Event) => { if (mine(e)) h.kick() }
    const onVisible = () => { if (document.visibilityState === 'visible') h.kick() }
    window.addEventListener(PARTICIPANTS_CHANGED_EVENT, onChanged)
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      pollRef.current = null
      h.stop()
      window.removeEventListener(PARTICIPANTS_CHANGED_EVENT, onChanged)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [taskNumber, refresh])

  if (!loaded || (!owner && people.length === 0)) return null

  // "jordan.example" reads like a system id — render the local part as a
  // human name ("Jordan Example"). The full email stays in the tooltip.
  // The name on file wins: it is the one their messages carry, and the
  // address can say something else entirely (a shared mailbox).
  const nameOf = (email: string) =>
    (email === owner ? ownerName : people.find(p => p.email === email)?.name || '') || labelFromEmail(email)

  const remove = (email: string) => {
    setPeople(prev => prev.filter(p => p.email !== email))
    removeParticipant(taskNumber, email)
      .then(() => announceParticipantsChanged(taskNumber))
      .catch(() => {})
  }

  // Guest links: with the org setting on, the server tags each
  // participant with their link state. Absent field = feature off = no UI.
  const guestOf = (email: string) => people.find(p => p.email === email)?.guest_link
  const revokeGuest = (email: string) => {
    if (!window.confirm(`Turn off ${email}'s guest link? They stay on the thread, but the link in their invite stops working.`)) return
    setPeople(prev => prev.map(p => (p.email === email ? { ...p, guest_link: 'revoked' } : p)))
    revokeGuestLink(taskNumber, email).catch(() => { void refresh() })
  }
  const guestBadge = (email: string) => {
    const st = guestOf(email)
    if (!st) return null
    if (st !== 'active') {
      return (
        <span title={`Guest link ${st}`} className="text-[9px] uppercase tracking-wide text-ink-muted">
          link {st}
        </span>
      )
    }
    return (
      <button
        type="button"
        title="Guest link active: they can read this thread without an account. Click to turn it off."
        aria-label={`Turn off guest link for ${email}`}
        onClick={() => revokeGuest(email)}
        className="rounded-pill border border-line px-1 text-[9px] uppercase tracking-wide text-ink-muted hover:text-red"
      >
        guest link
      </button>
    )
  }

  const chip = (email: string, isOwner: boolean) => {
    const label = nameOf(email)
    const person = personFromName(label, { email, id: `pt_${email}` })
    return (
      <span
        key={email}
        title={`${email}${isOwner ? ' · owner' : ''}`}
        className="inline-flex items-center gap-1.5 rounded-pill border border-line bg-paper/70 px-2 py-0.5 text-2xs text-ink-soft"
      >
        <ContactChip label={label} email={email}>
          <span className="inline-flex items-center gap-1.5">
            <Avatar person={person} size="xs" />
            {label}
          </span>
        </ContactChip>
        {!isOwner && guestBadge(email)}
        {isOwner ? (
          <span className="text-[9px] font-semibold uppercase tracking-wide text-ink-muted">owner</span>
        ) : (
          <button
            type="button"
            aria-label={`Remove ${email}`}
            onClick={() => remove(email)}
            className="-mr-0.5 rounded-pill p-0.5 text-ink-muted hover:text-red"
          >
            <X size={9} weight="bold" />
          </button>
        )}
      </span>
    )
  }

  const submit = (raw?: string) => {
    const email = (raw ?? draft).trim().toLowerCase()
    if (!email.includes('@')) return
    setPeople(prev => (prev.some(p => p.email === email) ? prev : [...prev, { email, via: 'manual' }]))
    setDraft('')
    setAdding(false)
    addParticipant(taskNumber, email)
      .then(res => {
        // Tell the composer (and any other listener) so its share nudge
        // stops offering to share with someone who now has access.
        announceParticipantsChanged(taskNumber)
        // Org-invite promotion: the recipient can't sign in
        // without an org account; an admin+ sharer gets a one-tap add.
        if (res?.can_invite_to_org) {
          setOrgPrompt({ email, role: res.suggested_role === 'member' ? 'member' : 'guest' })
        }
      })
      .catch(() => {})
  }


  const others = people.filter(p => p.email !== owner)
  const visible = others.slice(0, VISIBLE_MAX)
  const hidden = others.slice(VISIBLE_MAX)

  return (
    <div className="flex shrink-0 flex-nowrap items-center gap-1.5">
      <UsersThree size={13} weight="bold" className="shrink-0 text-ink-muted" />
      {owner && chip(owner, true)}
      {visible.map(p => chip(p.email, false))}
      {hidden.length > 0 && (
        <>
          <button
            ref={overflowBtnRef}
            type="button"
            aria-haspopup="menu"
            aria-expanded={overflowOpen}
            aria-label={`${hidden.length} more participant${hidden.length === 1 ? '' : 's'}`}
            onClick={() => setOverflowOpen(o => !o)}
            className="shrink-0 rounded-pill border border-line bg-paper/70 px-2 py-0.5 text-2xs font-medium text-ink-soft hover:bg-bubble"
          >
            +{hidden.length}
          </button>
          <HeaderPopover
            open={overflowOpen}
            rect={overflowRect}
            onClose={() => { setOverflowOpen(false); setPopAdding(false) }}
            fill={false}
            align="right"
            role="menu"
            label="More participants"
            className="w-64"
          >
            {/* The full list, one person per row with a real-size Remove
                target (the inline chip's 9px X was the only remove UI, and
                too small to hit on a phone), then "Add person" at the
                bottom. */}
            <ul className="flex max-h-[50vh] flex-col overflow-y-auto py-1">
              {hidden.map(p => {
                const label = nameOf(p.email)
                return (
                  <li key={p.email} className="flex items-center gap-2 px-3 py-1.5">
                    <Avatar person={personFromName(label, { email: p.email, id: `pt_${p.email}` })} size="xs" />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-xs text-ink">{label}</span>
                      <span className="block truncate text-[10px] text-ink-muted">{p.email}</span>
                    </span>
                    {guestBadge(p.email)}
                    <button
                      type="button"
                      aria-label={`Remove ${p.email}`}
                      title="Remove from thread"
                      onClick={() => remove(p.email)}
                      className="flex h-7 w-7 shrink-0 items-center justify-center rounded-pill text-ink-muted hover:bg-bubble hover:text-red"
                    >
                      <X size={12} weight="bold" />
                    </button>
                  </li>
                )
              })}
            </ul>
            <div className="border-t border-line p-2">
              {popAdding ? (
                <span
                  className="flex items-center gap-1"
                  onKeyDown={e => { if (e.key === 'Escape') setPopAdding(false) }}
                >
                  <span className="min-w-0 flex-1">
                    <ContactPillInput
                      value={[]}
                      onChange={next => {
                        const email = next[next.length - 1]
                        if (email) { submit(email); setPopAdding(false) }
                      }}
                      placeholder="name or email…"
                      ariaLabel="Add participant"
                    />
                  </span>
                  <button
                    type="button"
                    aria-label="Cancel adding participant"
                    onClick={() => setPopAdding(false)}
                    className="rounded-pill p-1 text-ink-muted hover:text-ink"
                  >
                    <X size={10} weight="bold" />
                  </button>
                </span>
              ) : (
                <button
                  type="button"
                  onClick={() => setPopAdding(true)}
                  className="flex w-full items-center gap-2 rounded-md px-1 py-1.5 text-xs font-medium text-echo-deep hover:bg-bubble"
                >
                  <UserPlus size={14} weight="bold" />
                  Add person
                </button>
              )}
            </div>
          </HeaderPopover>
        </>
      )}
      {adding ? (
        // Directory typeahead (the "invite people" dropdown): the
        // same GET /api/contacts picker the email cards use, in single-add
        // mode — picking (or free-typing) an address submits it immediately.
        // A bare email <input> here silently no-op'd on names ("jord…"),
        // which read as the dropdown having vanished.
        <span
          className="inline-flex min-w-52 items-center gap-1"
          onKeyDown={e => {
            if (e.key === 'Escape') { setAdding(false); setDraft('') }
          }}
        >
          <ContactPillInput
            value={[]}
            onChange={next => { const email = next[next.length - 1]; if (email) submit(email) }}
            placeholder="name or email…"
            ariaLabel="Add participant"
          />
          <button
            type="button"
            aria-label="Cancel adding participant"
            onClick={() => { setAdding(false); setDraft('') }}
            className="rounded-pill p-0.5 text-ink-muted hover:text-ink"
          >
            <X size={9} weight="bold" />
          </button>
        </span>
      ) : (
        <button
          type="button"
          aria-label="Add participant"
          onClick={() => setAdding(true)}
          className="rounded-pill border border-dashed border-line p-1 text-ink-muted transition-colors hover:text-ink"
        >
          <Plus size={10} weight="bold" />
        </button>
      )}
      {orgPrompt && (
        <span className="flex items-center gap-1.5 rounded-pill bg-sand-soft px-2 py-0.5 text-2xs text-ink-soft">
          {orgPrompt.email} isn&apos;t in the org yet —
          <button
            type="button"
            disabled={orgBusy}
            onClick={acceptOrgPrompt}
            className="font-semibold text-echo-deep underline decoration-echo/40 underline-offset-2 hover:decoration-echo-deep disabled:opacity-50"
          >
            add as {orgPrompt.role}
          </button>
          <button
            type="button"
            aria-label="Dismiss"
            onClick={() => setOrgPrompt(null)}
            className="rounded-pill p-0.5 text-ink-muted hover:text-ink"
          >
            <X size={9} weight="bold" />
          </button>
        </span>
      )}
    </div>
  )
}
