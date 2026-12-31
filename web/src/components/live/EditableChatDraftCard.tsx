import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { CardFooter } from './CardChrome'
import { PaperPlaneTilt, CheckCircle, CircleNotch, WarningCircle, Trash, At, Plus, UserPlus, X } from '@phosphor-icons/react'
import clsx from 'clsx'
import { StatePill } from '../ui'
import { EmailBodyEditor } from './EmailBodyEditor'
import { ScheduleControl } from './ScheduleControl'
import { asShown, useServedChange } from '../../lib/shownCard'
import { createPortal } from 'react-dom'
import {
  updateDraft,
  getDraftStatus,
  getTeamsMembers,
  resolveTeamsPerson,
  addTeamsMember,
  listTeamsChannels,
  listSlackChannels,
  searchContacts,
  type Contact,
  type DraftMeta,
  type DraftSendSnapshot,
  type TeamsMember,
  type TeamsCandidate,
  type TeamsChannelOption,
  type SlackChannelOption,
} from '../../lib/api'
import { isUserSendAs } from '../../lib/legacyNames'

const AT_RE = /@([A-Za-z][\w.\-']*)/g

/** Match @names in the body against the Teams roster (first- or full-name,
 *  case-insensitive) — mirrors the backend's _resolve_mentions so the card
 *  shows exactly who will be pinged and which @names won't. */
function analyzeMentions(body: string, members: TeamsMember[]) {
  const byName = new Map<string, TeamsMember>()
  for (const m of members) {
    byName.set(m.name.toLowerCase(), m)
    byName.set(m.first.toLowerCase(), m)
  }
  const matched: TeamsMember[] = []
  const unmatched: string[] = []
  const seen = new Set<string>()
  for (const mt of body.matchAll(AT_RE)) {
    const raw = mt[1]
    const hit = byName.get(raw.toLowerCase())
    if (hit) {
      if (!seen.has(hit.id)) { matched.push(hit); seen.add(hit.id) }
    } else if (!unmatched.includes(raw)) {
      unmatched.push(raw)
    }
  }
  return { matched, unmatched }
}

/**
 * Editable draft card for a CHAT message (Slack or Teams) — mirrors the email
 * draft card's discipline (edit the body, then Send) but for a channel post.
 * The body edits are PATCHed to the stored draft (synthetic slugs update the
 * saved meta), so Send dispatches exactly what's on the card. @Name in a Teams
 * body becomes a real mention when it posts.
 */

const DEBOUNCE_MS = 600

function metaBody(meta: DraftMeta | undefined): string {
  const b = (meta as { body?: unknown } | undefined)?.body
  return typeof b === 'string' ? b : ''
}

/** Mirror the backend's Slack send-identity rule (draft_send._send_slack):
 *  send_as in {user,me,<legacy label>} posts as the person (their own DM via the user
 *  token); anything else/unset posts from the Neo account. Keep this
 *  byte-compatible so the card's "From" never lies about who it sends as. */
type ChatSendAs = 'echo' | 'user'
function asChatSendAs(v: unknown): ChatSendAs {
  return isUserSendAs(v) ? 'user' : 'echo'
}

type ChatKind = 'slack' | 'teams' | 'imessage'

function destinationLabel(kind: ChatKind, meta: DraftMeta | undefined): string {
  const m = (meta ?? {}) as Record<string, unknown>
  if (kind === 'slack') {
    return slackLabel(slackTarget(meta), null)
  }
  if (kind === 'imessage') {
    // Where the Mac will really send it, as the server resolved it. `to` is
    // only a name somebody typed, so it is never shown as the destination
    // while there is a conversation or a number (see textNamedAs).
    const real = (m._target as { label?: unknown } | undefined)?.label
    if (typeof real === 'string' && real) return real
    const raw = String(m.chat_guid || m.handle || m.to || '')
    return raw ? raw.split(';').pop() || raw : 'No number or conversation yet'
  }
  // Web-born drafts name their destination in `channel`; thread-born ones may
  // carry channel_name/conversation_name from the connector. Show WHERE this
  // will land + whether it's a reply or a fresh channel post, so the card
  // answers "where is this going?" without digging.
  const name = (m.channel ?? m.channel_name ?? m.conversation_name) as string | undefined
  const mode = m.reply_to_id ? 'reply in thread' : 'new post'
  return name ? `Teams · #${String(name).replace(/^#/, '')} · ${mode}` : `Teams · ${mode}`
}

/** The name a text was drafted with, when the real destination does not carry
 *  it: said beside the destination as a claim, never as the destination. */
function textNamedAs(meta: DraftMeta | undefined): string {
  const to = (meta as Record<string, unknown> | undefined)?.to
  const name = typeof to === 'string' ? to.trim() : ''
  return name && !destinationLabel('imessage', meta).includes(name) ? name : ''
}

/** A Slack CONVERSATION id — C… (channel or modern group DM), G… (legacy
 *  private group / MPIM), D… (1:1 DM). All of them are raw ids the card must
 *  resolve to words rather than print, so all of them are matched here. */
const SLACK_CHANNEL_ID_RE = /^[CGD][A-Z0-9]{6,}$/
/** A Slack USER id (U… / W… for Enterprise Grid). A person, never a channel. */
const SLACK_USER_ID_RE = /^[UW][A-Z0-9]{6,}$/

/** The destination as the SERVER resolved it (neo/domain/slack_target.py,
 *  projected as draft_meta._target on every thread read): "Sam Member" for a
 *  U… id, "qa" for a channel id, a group DM's people. The fix put
 *  this on the read-only Slack card in DraftCard.tsx, but every Slack draft
 *  with a draft_id renders HERE instead, so it never reached a real card. */
function serverSlackLabel(meta: DraftMeta | undefined): string | null {
  const t = (meta as Record<string, unknown> | undefined)?._target as
    { label?: unknown; kind?: unknown } | undefined
  if (!t || typeof t.label !== 'string' || !t.label || t.kind === 'unknown') return null
  return t.kind === 'channel' ? `#${t.label.replace(/^#/, '')}` : t.label
}

/** What a Slack draft is aimed at, as the brain wrote it: a channel name, a
 *  '#channel', a raw channel id, or a person (name/email) for a DM. */
function slackTarget(meta: DraftMeta | undefined): string {
  const m = (meta ?? {}) as Record<string, unknown>
  const raw = (m.channel ?? m.to ?? m.user) as unknown
  return typeof raw === 'string' ? raw.trim() : ''
}

/**
 * Human label for a Slack destination. A raw conversation id is resolved
 * through the conversation list — never printed bare, which is what the card
 * did for a GROUP DM (`<group-dm-id>` instead of "Jordan Example, Riley Example"),
 * because the list only ever asked Slack for channels and so never contained
 * one. '#' is added ONLY for a real channel: a group DM is
 * people, and prefixing it with a hash claims a channel that doesn't exist.
 * A person target (email, or a name with a space) keeps its own spelling.
 */
function slackLabel(target: string, channels: SlackChannelOption[] | null): string {
  if (!target) return 'Slack'
  const bare = target.replace(/^#/, '')
  // A raw Slack USER id is a person, never a channel: without this it fell
  // through to the bare-name branch below and printed "#<user-id>".
  // The server's _target normally supplies the name; this
  // is the no-name fallback, and it must not claim a channel.
  if (SLACK_USER_ID_RE.test(bare)) return bare
  if (SLACK_CHANNEL_ID_RE.test(bare)) {
    const hit = channels?.find(c => c.id === bare)
    if (!hit) return channels ? bare : 'Resolving…'
    return hit.kind === 'group_dm' ? hit.name : `#${hit.name}`
  }
  if (target.startsWith('#')) return `#${bare}`
  if (target.includes('@') || target.includes(' ')) return target
  return `#${bare}`
}

/** What a picked option becomes in the draft's `channel` field. A channel is
 *  addressed by NAME (the backend re-proves it resolves); a group DM has no
 *  addressable name, so it is addressed by its id — which the send path
 *  already posts to directly. */
function slackTargetFor(opt: SlackChannelOption): string {
  return opt.kind === 'group_dm' ? opt.id : opt.name
}

/** One in-flight/settled fetch of the channel list, shared by every Slack card
 *  on the page — a thread with several drafts shouldn't hit Slack once each. */
let slackChannelsPromise: Promise<SlackChannelOption[]> | null = null
function loadSlackChannels(): Promise<SlackChannelOption[]> {
  if (!slackChannelsPromise) {
    slackChannelsPromise = listSlackChannels()
      .then(r => r.channels)
      .catch(e => {
        slackChannelsPromise = null // let the next card/open retry
        throw e
      })
  }
  return slackChannelsPromise
}

/**
 * Editable destination for a Slack draft. Mirrors the Teams ChannelPicker:
 * click the target, pick a channel, and the draft is retargeted via
 * PATCH {channel} (the backend proves the name resolves before storing it).
 * It also resolves a raw channel id to its name for display, so the card
 * answers "where is this going?" in words.
 */
function SlackDestination({
  taskNumber,
  draftId,
  meta,
  editable,
  accent,
  override,
  onRetargeted,
}: {
  taskNumber: number | string
  draftId: string
  meta: DraftMeta | undefined
  editable: boolean
  accent: string
  override: string | null
  /** The new target's label, and the card fields the change left behind. */
  onRetargeted: (channel: string, changed: Record<string, unknown>) => void
}) {
  const target = override ?? slackTarget(meta)
  const [channels, setChannels] = useState<SlackChannelOption[] | null>(null)
  const [open, setOpen] = useState(false)
  const [q, setQ] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  // People, from the same federated directory the participants row uses. The
  // picker used to list only channels and group DMs, so "Sam" found the
  // group DM he is in and never Sam himself.
  const [people, setPeople] = useState<Contact[]>([])
  const [pickedLabel, setPickedLabel] = useState<string | null>(null)
  useEffect(() => {
    if (!open || q.trim().length < 2) { setPeople([]); return }
    const ac = new AbortController()
    const t = window.setTimeout(() => {
      searchContacts(q.trim(), ac.signal)
        .then(r => setPeople(r.contacts))
        .catch(() => { /* a superseded keystroke */ })
    }, 200)
    return () => { window.clearTimeout(t); ac.abort() }
  }, [open, q])

  // Resolve an id -> name for the LABEL without waiting for a click; a name
  // target needs no lookup, so most cards never make this call.
  const needsLookup = !(!override && serverSlackLabel(meta)) && SLACK_CHANNEL_ID_RE.test(target.replace(/^#/, ''))
  useEffect(() => {
    if (channels || (!needsLookup && !open)) return
    let alive = true
    loadSlackChannels()
      .then(cs => { if (alive) setChannels(cs) })
      .catch(() => { if (alive && open) setErr('Couldn’t load channels') })
    return () => { alive = false }
  }, [channels, needsLookup, open])

  // The server's resolved name wins until the user retargets on this card
  // (then `override` is the new channel and the picker list labels it).
  const label = pickedLabel ?? ((!override && serverSlackLabel(meta)) || slackLabel(target, channels))
  const matches = useMemo(() => {
    const needle = q.trim().toLowerCase().replace(/^#/, '')
    const all = channels ?? []
    // A group DM's `name` IS its people, so typing "riley" finds it.
    return needle ? all.filter(c => c.name.toLowerCase().includes(needle)) : all
  }, [channels, q])

  const pick = async (opt: SlackChannelOption) => {
    setBusy(opt.id)
    setErr(null)
    try {
      const next = slackTargetFor(opt)
      await updateDraft(taskNumber, draftId, { channel: next })
      setPickedLabel(null)
      onRetargeted(next, { channel: next.replace(/^#+/, ''), to: undefined, user: undefined })
      setOpen(false)
      setQ('')
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Retarget failed')
    } finally {
      setBusy(null)
    }
  }
  // A person is a DM: PATCH {to: email}. The server clears the old channel
  // (_slack_retarget) and the send path opens the DM by email.
  const pickPerson = async (p: Contact) => {
    setBusy(p.email)
    setErr(null)
    try {
      await updateDraft(taskNumber, draftId, { to: p.email })
      setPickedLabel(p.name || p.email)
      onRetargeted(p.email, { to: p.email, channel: undefined })
      setOpen(false)
      setQ('')
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Retarget failed')
    } finally {
      setBusy(null)
    }
  }


  if (!editable) {
    return <span className={clsx('font-medium', accent)}>{label}</span>
  }
  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        title="Change where this goes"
        className={clsx(
          'inline-flex items-center gap-1 rounded-sm font-medium underline decoration-dotted underline-offset-2',
          'hover:brightness-110 focus:outline-none focus-visible:ring-2 focus-visible:ring-purple',
          accent,
        )}
      >
        {label}
      </button>
      {open &&
        createPortal(
          <div
            className="va-fixed fixed inset-0 z-[100] flex items-center justify-center bg-black/40 p-4 backdrop-blur-sm"
            onClick={() => setOpen(false)}
          >
            <div
              className="va-cap flex max-h-[70vh] w-full max-w-[22rem] flex-col rounded-card border border-line bg-paper p-3 shadow-soft"
              onClick={e => e.stopPropagation()}
            >
              <div className="mb-2 px-1 text-[15px] font-medium text-ink">Send to</div>
              <input
                autoFocus
                value={q}
                onChange={e => setQ(e.target.value)}
                placeholder="Search people, channels and group DMs"
                aria-label="Search people, channels and group DMs"
                className="mb-2 w-full rounded-card border border-line bg-canvas px-2 py-1.5 text-[14px] text-ink placeholder:text-ink-muted focus:outline-none focus-visible:ring-2 focus-visible:ring-purple"
              />
              <div className="min-h-0 flex-1 overflow-y-auto">
                {!channels && !err && (
                  <div className="flex items-center gap-2 px-1 py-2 text-[13px] text-ink-muted">
                    <CircleNotch size={14} className="animate-spin" /> Loading channels…
                  </div>
                )}
                {err && <p className="px-1 py-1 text-2xs text-red">{err}</p>}
                {people.map(p => (
                  <button
                    key={`person:${p.email}`}
                    type="button"
                    disabled={busy != null}
                    onClick={() => pickPerson(p)}
                    className="flex w-full items-baseline justify-between gap-3 rounded-card px-2 py-2 text-left transition-colors hover:bg-bubble disabled:opacity-60"
                  >
                    <span className="min-w-0 truncate text-[14px] font-medium text-ink">{p.name || p.email}</span>
                    <span className="shrink-0 text-2xs uppercase tracking-wide text-ink-muted">
                      {busy === p.email ? 'Retargeting…' : 'Person'}
                    </span>
                  </button>
                ))}
                {channels && matches.length === 0 && people.length === 0 && !err && (
                  <p className="px-1 py-2 text-[13px] text-ink-muted">
                    Nothing matches “{q}”.
                  </p>
                )}
                {matches.map(opt => (
                  <button
                    key={opt.id}
                    type="button"
                    disabled={busy != null}
                    onClick={() => pick(opt)}
                    className="flex w-full items-baseline justify-between gap-3 rounded-card px-2 py-2 text-left transition-colors hover:bg-bubble disabled:opacity-60"
                  >
                    <span className="min-w-0 truncate text-[14px] font-medium text-ink">
                      {opt.kind === 'group_dm' ? opt.name : `#${opt.name}`}
                    </span>
                    <span className="shrink-0 text-2xs uppercase tracking-wide text-ink-muted">
                      {busy === opt.id
                        ? 'Retargeting…'
                        : opt.kind === 'group_dm'
                          ? 'Group DM'
                          : opt.is_private
                            ? 'Private'
                            : opt.is_member
                              ? 'Member'
                              : 'Not joined'}
                    </span>
                  </button>
                ))}
              </div>
            </div>
          </div>,
          document.body,
        )}
    </>
  )
}

type SaveState = 'idle' | 'saving' | 'saved' | 'error'

/**
 * Clickable destination for a Teams draft: opens a picker of every channel
 * across the user's joined teams (GET /api/teams/channels) and retargets the
 * draft via PATCH {channel} — the backend re-resolves ids + refreshes the
 * thread's Teams ctx so Send and add-to-channel follow the new destination.
 */
function ChannelPicker({
  taskNumber,
  draftId,
  label,
  accent,
  onRetargeted,
}: {
  taskNumber: number | string
  draftId: string
  label: string
  accent: string
  /** The new target's label, and the card fields the change left behind. */
  onRetargeted: (channel: string, changed: Record<string, unknown>) => void
}) {
  const [open, setOpen] = useState(false)
  const [options, setOptions] = useState<TeamsChannelOption[] | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  useEffect(() => {
    if (!open || options) return
    const ctrl = new AbortController()
    listTeamsChannels(ctrl.signal)
      .then(r => setOptions(r.channels))
      .catch(() => setErr('Couldn’t load channels'))
    return () => ctrl.abort()
  }, [open, options])
  const pick = async (opt: TeamsChannelOption) => {
    setBusy(opt.channel_id)
    setErr(null)
    try {
      await updateDraft(taskNumber, draftId, { channel: opt.channel })
      onRetargeted(opt.channel, {
        channel: opt.channel, service_url: undefined, conversation_id: undefined, reply_to_id: undefined,
      })
      setOpen(false)
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Retarget failed')
    } finally {
      setBusy(null)
    }
  }
  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        title="Change the destination channel"
        className={clsx(
          'inline-flex items-center gap-1 rounded-sm font-medium underline decoration-dotted underline-offset-2',
          'hover:brightness-110 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
          accent,
        )}
      >
        {label}
      </button>
      {open &&
        createPortal(
          <div
            className="va-fixed fixed inset-0 z-[100] flex items-center justify-center bg-black/40 p-4 backdrop-blur-sm"
            onClick={() => setOpen(false)}
          >
            <div
              className="va-cap max-h-[70vh] w-full max-w-[22rem] overflow-y-auto rounded-card border border-line bg-paper p-3 shadow-soft"
              onClick={e => e.stopPropagation()}
            >
              <div className="mb-2 px-1 text-[15px] font-medium text-ink">Post to channel</div>
              {!options && !err && (
                <div className="flex items-center gap-2 px-1 py-2 text-[13px] text-ink-muted">
                  <CircleNotch size={14} className="animate-spin" /> Loading channels…
                </div>
              )}
              {err && <p className="px-1 py-1 text-2xs text-red">{err}</p>}
              {options?.map(opt => (
                <button
                  key={opt.channel_id}
                  type="button"
                  disabled={busy != null}
                  onClick={() => pick(opt)}
                  className="flex w-full items-baseline justify-between gap-3 rounded-card px-2 py-2 text-left transition-colors hover:bg-bubble disabled:opacity-60"
                >
                  <span className="text-[14px] font-medium text-ink">#{opt.channel}</span>
                  <span className="text-2xs uppercase tracking-wide text-ink-muted">
                    {busy === opt.channel_id ? 'Retargeting…' : opt.team}
                  </span>
                </button>
              ))}
            </div>
          </div>,
          document.body,
        )}
    </>
  )
}

export function EditableChatDraftCard({
  taskNumber,
  draftId,
  meta,
  kind,
  onSend,
  onDiscard,
}: {
  taskNumber: number | string
  draftId: string
  meta: DraftMeta | undefined
  kind: ChatKind
  onSend: (snapshot?: DraftSendSnapshot) => Promise<void>
  onDiscard?: () => Promise<void>
}) {
  const [body, setBody] = useState<string>(() => metaBody(meta))
  const serverRef = useRef<string>(body)
  const [save, setSave] = useState<SaveState>('idle')
  // Slack-only "From" identity (You vs Neo). Seeded from the stored send_as,
  // persisted on change. Teams has no user-identity post path (the Bot
  // Framework always posts as the Neo app), so the selector is Slack-only.
  const [sendAs, setSendAs] = useState<ChatSendAs>(() =>
    asChatSendAs((meta as { send_as?: unknown } | undefined)?.send_as),
  )
  const [sendAsErr, setSendAsErr] = useState<string | null>(null)
  const [sending, setSending] = useState(false)
  const [sent, setSent] = useState<boolean>(() => Boolean((meta as { sent?: boolean } | undefined)?.sent))
  const [err, setErr] = useState<string | null>(null)
  const [members, setMembers] = useState<TeamsMember[]>([])
  const [showPicker, setShowPicker] = useState(false)
  // Add-to-channel flow (teams): the unmatched @name whose panel is open, the
  // directory candidates for it, and the in-flight/result state.
  const [addFor, setAddFor] = useState<string | null>(null)
  const [candidates, setCandidates] = useState<TeamsCandidate[]>([])
  const [resolving, setResolving] = useState(false)
  const [addOwner, setAddOwner] = useState(false)
  const [addBusy, setAddBusy] = useState<string | null>(null)
  const [addErr, setAddErr] = useState<string | null>(null)
  const [addedNote, setAddedNote] = useState<string | null>(null)
  const debounceRef = useRef<number | undefined>(undefined)
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      if (debounceRef.current) window.clearTimeout(debounceRef.current)
    }
  }, [])
  useEffect(() => {
    if ((meta as { sent?: boolean } | undefined)?.sent) setSent(true)
  }, [meta])
  // Pending scheduled send — hydrated once from the server so the
  // "Scheduled · …" pill survives reload/remount (same fix as the email
  // card; without this the pill only lived in the click's local state).
  const [schedAt, setSchedAt] = useState<number | null>(null)
  // Channel retarget (teams): the picked channel wins over meta for display
  // until the server round-trips the meta update.
  const [channelOverride, setChannelOverride] = useState<string | null>(null)
  const [destChanged, setDestChanged] = useState<Record<string, unknown>>({})
  const retargeted = (label: string, changed: Record<string, unknown>) => {
    setChannelOverride(label)
    setDestChanged(changed)
  }
  // The served card changed (a reload after a turn rewrote it): display it.
  useServedChange(metaBody(meta), () => {
    if (body !== serverRef.current) return // unsaved typing wins
    serverRef.current = metaBody(meta)
    setBody(serverRef.current)
  })
  const servedSendAs = (meta as { send_as?: unknown } | undefined)?.send_as
  useServedChange(asChatSendAs(servedSendAs), () => setSendAs(asChatSendAs(servedSendAs)))
  const m0 = (meta ?? {}) as Record<string, unknown>
  useServedChange(
    JSON.stringify([m0.channel, m0.to, m0.user, m0.service_url, m0.conversation_id, m0.reply_to_id]),
    () => { setChannelOverride(null); setDestChanged({}) },
  )
  /** What this card displays. The text goes back only when it was edited here:
   *  the served text shows names where the stored one has the app's mentions. */
  const displayed = (): DraftSendSnapshot => ({
    ...(body !== metaBody(meta) ? { body } : {}),
    shown: asShown(meta, {
      ...destChanged,
      ...(sendAs !== asChatSendAs(servedSendAs) ? { send_as: sendAs } : {}),
    }),
  })
  const schedLocalRef = useRef(0)
  useEffect(() => {
    if (sent || !draftId) return
    const ctrl = new AbortController()
    getDraftStatus(taskNumber, draftId, ctrl.signal)
      .then(r => {
        if (!mounted.current) return
        if (r.sent) setSent(true)
        if (r.scheduled_at !== undefined && Date.now() - schedLocalRef.current > 10_000) {
          setSchedAt(r.scheduled_at ?? null)
        }
      })
      .catch(() => {})
    return () => ctrl.abort()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskNumber, draftId])

  const commit = useCallback(
    async (next: string) => {
      if (next === serverRef.current) return
      setSave('saving')
      try {
        await updateDraft(taskNumber, draftId, { body: next })
        serverRef.current = next
        if (mounted.current) {
          setSave('saved')
          window.setTimeout(() => mounted.current && setSave('idle'), 1400)
        }
      } catch (e) {
        if (mounted.current) setSave('error')
      }
    },
    [taskNumber, draftId],
  )

  // Teams roster (contacts) so the card can pick @mentions from the real
  // channel members and flag @names that aren't in it. Extracted so an add
  // can refresh it — a newly-added member then flips from amber to green.
  const loadRoster = useCallback(
    (signal?: AbortSignal) => {
      if (kind !== 'teams') return
      getTeamsMembers(taskNumber, signal)
        .then(r => mounted.current && setMembers(r.members || []))
        .catch(() => {})
    },
    [kind, taskNumber],
  )
  useEffect(() => {
    const ctrl = new AbortController()
    loadRoster(ctrl.signal)
    return () => ctrl.abort()
  }, [loadRoster])

  // Open the add panel for an unmatched @name → resolve directory candidates.
  const openAdd = useCallback(
    (rawName: string) => {
      const name = rawName.replace(/[._-]+/g, ' ').trim()
      setAddFor(rawName)
      setAddErr(null)
      setAddedNote(null)
      setAddOwner(false)
      setCandidates([])
      setResolving(true)
      resolveTeamsPerson(taskNumber, name)
        .then(r => mounted.current && setCandidates(r.candidates || []))
        .catch(() => mounted.current && setCandidates([]))
        .finally(() => mounted.current && setResolving(false))
    },
    [taskNumber],
  )

  const doAdd = useCallback(
    async (person: TeamsCandidate) => {
      const isGuest = person.internal === false
      setAddBusy(person.email)
      setAddErr(null)
      try {
        const r = await addTeamsMember(
          taskNumber,
          { email: person.email, name: person.name },
          { asOwner: addOwner, allowGuest: isGuest },
        )
        if (!mounted.current) return
        const verb = r.already ? 'is already in' : r.guest ? 'invited as a guest to' : 'added to'
        setAddedNote(
          `${r.added.name} ${verb} the channel` + (addOwner ? ' as owner' : ''),
        )
        setAddFor(null)
        loadRoster() // refresh roster → the @name chip goes green
      } catch (e) {
        if (mounted.current) setAddErr(e instanceof Error ? e.message : 'Add failed')
      } finally {
        if (mounted.current) setAddBusy(null)
      }
    },
    [taskNumber, addOwner, loadRoster],
  )

  const { matched, unmatched } = useMemo(() => analyzeMentions(body, members), [body, members])
  const mentionedIds = new Set(matched.map(m => m.id))

  const insertMention = (first: string) => {
    const next = body.replace(/\s*$/, '') + (body.trim() ? ' ' : '') + `@${first} `
    setBody(next)
    void commit(next)
    setShowPicker(false)
  }

  const onBody = (next: string, immediate?: boolean) => {
    setBody(next)
    if (debounceRef.current) window.clearTimeout(debounceRef.current)
    if (immediate) void commit(next)
    else debounceRef.current = window.setTimeout(() => void commit(next), DEBOUNCE_MS)
  }

  const handleSend = async () => {
    setErr(null)
    if (debounceRef.current) window.clearTimeout(debounceRef.current)
    setSending(true)
    try {
      await commit(body) // flush latest edit before sending
      await onSend(displayed())
      if (mounted.current) setSent(true)
    } catch (e) {
      if (mounted.current) setErr(e instanceof Error ? e.message : 'Send failed')
    } finally {
      if (mounted.current) setSending(false)
    }
  }

  const handleDiscard = useCallback(async () => {
    if (!onDiscard) return
    if (!window.confirm('Discard this draft?')) return
    try {
      await onDiscard()
    } catch (e) {
      if (mounted.current) setErr(e instanceof Error ? e.message : 'Discard failed')
    }
  }, [onDiscard])

  const kindLabel = kind === 'slack' ? 'Slack' : kind === 'imessage' ? 'iMessage' : 'Teams'
  const accent = kind === 'slack' ? 'text-purple' : kind === 'imessage' ? 'text-green' : 'text-blue'
  const dot = kind === 'slack' ? 'bg-purple' : kind === 'imessage' ? 'bg-green' : 'bg-blue'

  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label={`${kindLabel} draft`}
        className="ml-12 max-w-[38rem] overflow-hidden rounded-card border border-line bg-paper shadow-soft"
      >
        <header className="flex items-center justify-between border-b border-line px-4 py-2.5">
          <div className="flex items-center gap-2 text-2xs uppercase tracking-wide text-ink-muted">
            <span className={clsx('inline-block h-1.5 w-1.5 rounded-pill', dot)} />
            {kindLabel} draft
          </div>
          <SaveIndicator state={save} />
        </header>

        {/* From (Slack only): send as YOU (your own DM, needs the chat:write
            user scope) or as the Neo account. Teams omits this — its posts
            always come from the Neo app via the Bot Framework connector. */}
        {kind === 'slack' && (
          <div className="flex items-baseline gap-3 border-b border-line px-4 py-2 text-[14px]">
            <span className="w-14 shrink-0 text-2xs uppercase tracking-wide text-ink-muted">From</span>
            {sent ? (
              <span className="text-ink-soft">{sendAs === 'user' ? 'You (your Slack)' : 'Neo'}</span>
            ) : (
              <div className="flex flex-wrap items-center gap-2">
                <select
                  value={sendAs}
                  onChange={async e => {
                    const next = asChatSendAs(e.target.value)
                    setSendAs(next)
                    setSendAsErr(null)
                    try {
                      await updateDraft(taskNumber, draftId, { send_as: next })
                    } catch (err) {
                      setSendAsErr(err instanceof Error ? err.message : 'Could not save')
                    }
                  }}
                  aria-label="Send as"
                  className="rounded-pill border border-line bg-canvas px-2 py-0.5 text-[13px] text-ink-soft focus:outline-none focus-visible:ring-2 focus-visible:ring-purple"
                >
                  <option value="user">You — your Slack DM</option>
                  <option value="echo">Neo</option>
                </select>
                {sendAsErr && <span className="text-2xs text-red">{sendAsErr}</span>}
              </div>
            )}
          </div>
        )}

        <div className="flex items-baseline gap-3 border-b border-line px-4 py-2 text-[14px]">
          <span className="w-14 shrink-0 text-2xs uppercase tracking-wide text-ink-muted">To</span>
          {kind === 'slack' ? (
            <SlackDestination
              taskNumber={taskNumber}
              draftId={draftId}
              meta={meta}
              editable={!sent}
              accent={accent}
              override={channelOverride}
              onRetargeted={retargeted}
            />
          ) : kind === 'teams' && !sent ? (
            <ChannelPicker
              taskNumber={taskNumber}
              draftId={draftId}
              label={channelOverride ? `Teams · #${channelOverride} · new post` : destinationLabel(kind, meta)}
              accent={accent}
              onRetargeted={retargeted}
            />
          ) : (
            <span className="flex min-w-0 flex-wrap items-baseline gap-x-2">
              <span className={clsx('min-w-0 font-medium', kind === 'imessage' && '[overflow-wrap:anywhere]', accent)}>
                {kind === 'teams' && channelOverride
                  ? `Teams · #${channelOverride} · new post`
                  : destinationLabel(kind, meta)}
              </span>
              {kind === 'imessage' && textNamedAs(meta) && (
                <span className="text-2xs text-ink-muted">
                  The draft calls this “{textNamedAs(meta)}”. Your contacts do not confirm it.
                </span>
              )}
            </span>
          )}
        </div>

        <div className="px-4 py-3">
          <EmailBodyEditor
            id={`chat-body-${draftId}`}
            value={body}
            disabled={sent}
            onBody={onBody}
          />
        </div>

        {/* Teams mentions from the real channel roster — who gets pinged, and
            which @names won't match anyone in the channel. */}
        {kind === 'teams' && (
          <div className="relative border-t border-line px-4 py-2.5">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="mr-0.5 inline-flex items-center gap-1 text-2xs uppercase tracking-wide text-ink-muted">
                <At size={12} weight="bold" /> Notifies
              </span>
              {matched.map(m => (
                <span
                  key={m.id}
                  title={m.name}
                  className="inline-flex items-center gap-1 rounded-pill bg-green-soft px-2 py-0.5 text-2xs font-medium text-green-deep"
                >
                  <At size={10} weight="bold" />
                  {m.first}
                </span>
              ))}
              {unmatched.map(u => (
                <button
                  key={u}
                  type="button"
                  disabled={sent}
                  onClick={() => (addFor === u ? setAddFor(null) : openAdd(u))}
                  title="Not in this channel — click to add them so the mention pings"
                  className={clsx(
                    'inline-flex items-center gap-1 rounded-pill px-2 py-0.5 text-2xs font-medium transition-colors',
                    'bg-amber/15 text-amber',
                    !sent && 'hover:bg-amber/25',
                    addFor === u && 'ring-1 ring-amber',
                  )}
                >
                  <WarningCircle size={10} weight="fill" />@{u} · not in channel
                  {!sent && <UserPlus size={11} weight="bold" className="ml-0.5 opacity-80" />}
                </button>
              ))}
              {matched.length === 0 && unmatched.length === 0 && (
                <span className="text-2xs text-ink-muted">no one yet</span>
              )}
              {!sent && (
                <button
                  type="button"
                  onClick={() => setShowPicker(v => !v)}
                  className="inline-flex items-center gap-1 rounded-pill border border-line px-2 py-0.5 text-2xs font-medium text-ink-soft transition-colors hover:border-ink hover:text-ink"
                >
                  <Plus size={11} weight="bold" /> Mention
                </button>
              )}
            </div>
            {showPicker && (
              <div className="absolute z-30 mt-1 max-h-56 w-56 overflow-auto rounded-card border border-line bg-paper shadow-soft">
                {members.filter(m => !mentionedIds.has(m.id)).length === 0 ? (
                  <p className="px-3 py-2 text-2xs text-ink-muted">Everyone's mentioned (or roster unavailable).</p>
                ) : (
                  members
                    .filter(m => !mentionedIds.has(m.id))
                    .map(m => (
                      <button
                        key={m.id}
                        type="button"
                        onClick={() => insertMention(m.first)}
                        className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[13px] transition-colors hover:bg-bubble"
                      >
                        <At size={12} weight="bold" className="text-ink-muted" />
                        {m.name}
                      </button>
                    ))
                )}
              </div>
            )}

            {/* Add-to-channel panel: resolve the unmatched @name to real people
                and add the right one so the mention actually pings. */}
            {addFor && (
              <div className="mt-2 rounded-card border border-amber/40 bg-amber/5 p-2.5">
                <div className="mb-1.5 flex items-center justify-between">
                  <span className="text-2xs font-medium text-ink-soft">
                    Add someone for <span className="text-amber">@{addFor}</span>
                  </span>
                  <button
                    type="button"
                    onClick={() => setAddFor(null)}
                    className="text-ink-muted transition-colors hover:text-ink"
                    aria-label="Close"
                  >
                    <X size={13} weight="bold" />
                  </button>
                </div>
                <label className="mb-1.5 flex items-center gap-1.5 text-2xs text-ink-soft">
                  <input
                    type="checkbox"
                    checked={addOwner}
                    onChange={e => setAddOwner(e.target.checked)}
                    className="h-3 w-3 accent-blue"
                  />
                  Add as owner (default is a member)
                </label>
                {resolving ? (
                  <p className="flex items-center gap-1 px-1 py-1 text-2xs text-ink-muted">
                    <CircleNotch size={12} weight="bold" className="animate-spin" /> Searching the directory…
                  </p>
                ) : candidates.length === 0 ? (
                  <p className="px-1 py-1 text-2xs text-ink-muted">
                    No directory match for “{addFor}”. Try their full name.
                  </p>
                ) : (
                  <div className="flex flex-col gap-1">
                    {candidates.map(c => (
                      <div
                        key={c.email}
                        className="flex items-center justify-between gap-2 rounded-card bg-paper px-2 py-1.5"
                      >
                        {(() => {
                          const isMember = c.internal !== false
                          const isGuest = !isMember && c.allowed_org === true
                          const blocked = !isMember && !isGuest
                          return (
                            <>
                              <div className="min-w-0">
                                <div className="flex items-center gap-1.5">
                                  <span className="truncate text-[13px] font-medium text-ink">{c.name}</span>
                                  {isGuest && (
                                    <span
                                      title="Approved partner org — invited as a guest, then added"
                                      className="shrink-0 rounded-pill bg-amber/15 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-amber"
                                    >
                                      partner
                                    </span>
                                  )}
                                  {blocked && (
                                    <span
                                      title="Not an approved org — an admin can add the domain in Org settings"
                                      className="shrink-0 rounded-pill bg-ink/10 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-ink-muted"
                                    >
                                      external
                                    </span>
                                  )}
                                </div>
                                <div className="truncate text-2xs text-ink-muted">{c.email}</div>
                              </div>
                              <button
                                type="button"
                                disabled={addBusy === c.email || blocked}
                                title={
                                  blocked
                                    ? 'Not an approved org — an admin can add the domain in Org settings'
                                    : isGuest
                                      ? 'Approved partner — invites them as a guest, then adds them'
                                      : undefined
                                }
                                onClick={() => void doAdd(c)}
                                className={clsx(
                                  'inline-flex shrink-0 items-center gap-1 rounded-pill px-2.5 py-1 text-2xs font-medium transition-colors',
                                  blocked
                                    ? 'cursor-not-allowed bg-ink/10 text-ink-muted'
                                    : isGuest
                                      ? 'bg-amber text-on-amber'
                                      : 'bg-blue text-on-blue',
                                  addBusy === c.email
                                    ? 'cursor-wait opacity-60'
                                    : !blocked && 'hover:brightness-110',
                                )}
                              >
                                {addBusy === c.email ? (
                                  <CircleNotch size={11} weight="bold" className="animate-spin" />
                                ) : (
                                  <UserPlus size={11} weight="bold" />
                                )}
                                {addBusy === c.email
                                  ? isGuest
                                    ? 'Inviting…'
                                    : 'Adding…'
                                  : blocked
                                    ? 'Not approved'
                                    : isGuest
                                      ? 'Invite as guest'
                                      : addOwner
                                        ? 'Add as owner'
                                        : 'Add'}
                              </button>
                            </>
                          )
                        })()}
                      </div>
                    ))}
                  </div>
                )}
                {addErr && <p className="mt-1.5 px-1 text-2xs text-red">{addErr}</p>}
              </div>
            )}
            {addedNote && !addFor && (
              <p className="mt-1.5 flex items-center gap-1 text-2xs text-green">
                <CheckCircle size={11} weight="fill" /> {addedNote}
              </p>
            )}
          </div>
        )}

        <CardFooter>
          {sent ? (
            <StatePill tone="green" size="md" className="shrink-0 whitespace-nowrap">
              <CheckCircle size={14} weight="fill" /> Sent
            </StatePill>
          ) : (
            <>
              {onDiscard && (
                <button
                  type="button"
                  onClick={handleDiscard}
                  disabled={sending}
                  className="mr-auto inline-flex items-center gap-1.5 rounded-pill px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink-muted transition-colors hover:bg-bubble hover:text-red"
                >
                  <Trash size={14} weight="bold" /> Discard
                </button>
              )}
              <ScheduleControl
                taskNumber={taskNumber}
                draftId={draftId}
                disabled={sending}
                initialScheduledAt={schedAt}
                beforeSchedule={async () => {
                  if (debounceRef.current) window.clearTimeout(debounceRef.current)
                  await commit(body)
                  return displayed()
                }}
                onScheduledChange={at => {
                  schedLocalRef.current = Date.now()
                  setSchedAt(at)
                }}
              />
              <button
                type="button"
                onClick={handleSend}
                disabled={sending}
                className={clsx(
                  'inline-flex items-center gap-1.5 rounded-pill px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-white transition-colors',
                  kind === 'slack' ? 'bg-purple' : kind === 'imessage' ? 'bg-green' : 'bg-blue',
                  sending ? 'cursor-wait opacity-60' : 'hover:brightness-110',
                )}
              >
                <PaperPlaneTilt size={14} weight="fill" />
                {sending ? 'Sending…' : 'Send'}
              </button>
            </>
          )}
        </CardFooter>
      </article>
      {err && <p className="ml-12 mt-1 text-2xs text-red">{err}</p>}
    </div>
  )
}

function SaveIndicator({ state }: { state: SaveState }) {
  if (state === 'saving')
    return (
      <span className="inline-flex items-center gap-1 text-2xs text-ink-muted">
        <CircleNotch size={12} weight="bold" className="animate-spin" /> Saving…
      </span>
    )
  if (state === 'saved')
    return (
      <span className="inline-flex items-center gap-1 text-2xs text-green">
        <CheckCircle size={12} weight="fill" /> Saved
      </span>
    )
  if (state === 'error')
    return (
      <span className="inline-flex items-center gap-1 text-2xs text-red">
        <WarningCircle size={12} weight="fill" /> Couldn't save
      </span>
    )
  return null
}
