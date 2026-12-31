import type { Msg, DraftMeta } from './api'
import { withoutRecordingFrames } from '../components/live/MessageList'
import { parseToolSummary } from '../components/ToolSummary'
import { cardHeadline } from './selfmod'
import { isOwnerMsg } from './legacyNames'

/** One thing hands-free mode can read aloud, in thread order. `id` is the
 *  message row's id as a string, so it matches the `data-mid` the message list
 *  stamps on every block — that's how the "now reading" marker finds the card
 *  to highlight and scroll to. */
export type Speakable = {
  id: string
  text: string
  /** Set when this item is an OPEN card: its `data-voice-card` id. The
   *  provider appends what the card offers right now ("Options: Discard,
   *  Schedule, Send.") at read time from the DOM (lib/cardVoice) — never from
   *  a type table — and listens for one of them next. */
  draftId?: string
}

/** The voice id of a card row that is still waiting on the owner, else null.
 *  Generic on purpose: which BUTTONS a card has is read from the DOM later;
 *  this only says whether the card is still open. */
export function openCardId(m: Msg): string | null {
  if (m.kind === 'action_confirm') {
    const answered = Boolean(m.confirmed) || Boolean((m.draft_meta as { dismissed?: boolean } | undefined)?.dismissed)
    return !answered && m.action_id ? String(m.action_id) : null
  }
  if (m.kind === 'connect' || m.kind === 'secret') {
    return !m.confirmed && m.draft_id ? String(m.draft_id) : null
  }
  if (m.kind !== 'draft' || !m.draft_id) return null
  const meta = (m.draft_meta ?? {}) as DraftMeta & { dismissed?: boolean; approved_by?: string }
  const type = String(meta.type ?? 'email').toLowerCase()
  if (meta.sent || meta.superseded_by || meta.dismissed) return null
  if (type === 'selfmod' && meta.approved_by) return null
  // Received / already-sent mail on display, and structural rows: not waiting on anyone.
  if (type === 'email' && meta.from) return null
  if (type === 'thread' || type === 'progress' || type === 'status' || type === 'app' || type === 'otp') return null
  return String(m.draft_id)
}

function asList(v: unknown): string[] {
  if (Array.isArray(v)) return v.map(x => String(x)).filter(Boolean)
  if (typeof v === 'string' && v.trim()) return [v.trim()]
  return []
}

/** Spoken rendering of a draft card. Cards are things Neo WROTE, and the owner's
 *  whole point is that the thread reads end to end ("there's more cards below
 *  to read that it wrote") — so a draft is read as its recipient + subject +
 *  body rather than skipped. Returns null for card types whose content is
 *  structural (a connect button, a browser replay): nothing to say. */
function draftSpeech(meta: DraftMeta | undefined): string | null {
  if (!meta) return null
  const type = String(meta.type ?? '').toLowerCase()
  const to = asList(meta.to).join(', ')
  const body = typeof meta.body === 'string' ? meta.body.trim() : ''
  switch (type) {
    case 'email': {
      const head = [
        to ? `Email draft to ${to}` : 'Email draft',
        meta.subject ? `Subject: ${meta.subject}` : '',
      ].filter(Boolean).join('. ')
      return [head, body].filter(Boolean).join('. ')
    }
    case 'slack':
    case 'teams':
    case 'imessage': {
      const label = type === 'imessage' ? 'Text message' : type === 'teams' ? 'Teams post' : 'Slack message'
      const head = to ? `${label} draft to ${to}` : `${label} draft`
      return [head, body].filter(Boolean).join('. ')
    }
    case 'buffer':
      return ['Social post draft', body].filter(Boolean).join('. ')
    case 'schedule':
    case 'calendar': {
      const n = Array.isArray(meta.slots) ? meta.slots.length : 0
      const title = meta.title ? `for ${meta.title}` : ''
      return n
        ? `Scheduling card ${title}, with ${n} proposed time${n === 1 ? '' : 's'}.`.replace(/\s+/g, ' ').trim()
        : `Scheduling card ${title}.`.replace(/\s+/g, ' ').trim()
    }
    case 'selfmod': {
      // The same headline the card draws — reading a raw commit subject
      // aloud ("let the worktree stage actually run as root") is the misread
      // that made the card sound like a privilege request.
      const branch = String(meta.branch ?? '')
      if (!branch) return meta.title ? `Approval card: ${meta.title}.` : 'Approval card.'
      return `Approval card: ${cardHeadline(branch, meta.title as string | undefined,
        asList(meta.commits), meta.title_from as string | undefined)}.`
    }
    case 'otp':
      // Never the code itself — it is live on screen and stale when spoken.
      return meta.title ? `One-time code card: ${meta.title}.` : 'One-time code card.'
    case 'app': {
      // The name only — the version is live in the card and would be stale
      // the moment it was spoken.
      const name = meta.display_name || meta.slug
      const note = typeof meta.note === 'string' ? meta.note.trim() : ''
      return [name ? `The ${name} app.` : 'An app card.', note].filter(Boolean).join(' ')
    }
    // browser replays, carts, youtube uploads and anything unknown are
    // structural/visual — reading them aloud would be noise.
    default:
      return body || null
  }
}

/** The thread, reduced to what should be read aloud, in order.
 *
 *  Excluded on purpose: the user's own messages and other humans' (hands-free
 *  reads NEO back to you), tool-call rows and their "(5 tool calls)" summary
 *  pills, recorder-frame-only messages, and action cards you have already
 *  answered (re-reading a settled question is noise). */
export function speakableItems(messages: Msg[]): Speakable[] {
  const out: Speakable[] = []
  for (const m of messages) {
    if (isOwnerMsg(m) || m.is_participant) continue
    // Neo's own scheduled pings (check-ins, detached-job finishes) are noise
    // in hands-free playback — they're Neo talking to itself, not to the
    // owner. The chip still shows and its own play button still works
    // (MessageBubble's ReminderMessage); this only drops it from the
    // auto-read queue.
    if (m.is_reminder) continue
    let text: string | null = null
    if (m.kind === 'message' || m.kind === 'progress') {
      const body = withoutRecordingFrames(m.body ?? '')
      if (!body || !body.trim()) continue
      if (parseToolSummary(body)) continue
      text = body
    } else if (m.kind === 'draft') {
      if (m.draft_meta?.type === 'browser') continue
      text = draftSpeech(m.draft_meta)
    } else if (m.kind === 'action_confirm') {
      const answered =
        Boolean(m.confirmed) ||
        Boolean((m.draft_meta as { dismissed?: boolean } | undefined)?.dismissed)
      if (answered) continue
      text = m.body ?? null
    } else if (m.kind === 'connect' || m.kind === 'secret') {
      // Screen-only cards are still announced, so "it needs the screen" is
      // heard rather than the card passing in silence.
      if (m.confirmed) continue
      const name = (m.draft_meta as { display_name?: string; label?: string; service?: string } | undefined)
      const what = name?.display_name || name?.label || name?.service
      text = m.kind === 'connect'
        ? `A connect card${what ? ` for ${what}` : ''}.`
        : `A secure entry card${what ? ` for ${what}` : ''}.`
    }
    if (text && text.trim()) {
      const cardId = openCardId(m)
      out.push(cardId ? { id: String(m.id), text: text.trim(), draftId: cardId } : { id: String(m.id), text: text.trim() })
    }
  }
  return out
}
