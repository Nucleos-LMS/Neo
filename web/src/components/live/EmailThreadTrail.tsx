import { useEffect, useRef, useState } from 'react'
import { CaretDown, CaretRight, Paperclip, Stack } from '@phosphor-icons/react'
import { Avatar } from '../Avatar'
import { personFromName } from '../../lib/live'
import { EmailBodyEditor } from './EmailBodyEditor'
import { RichBodyEditor } from './RichBodyEditor'
import { sanitizeEmailHtml } from '../../lib/emailHtml'
import { getDraftThread, type ThreadMessage, type ThreadAttachment } from '../../lib/api'

/**
 * Collapsed conversation trail (Gmail-style) shown ABOVE a reply draft.
 *
 * The prior emails in the Outlook conversation are collapsed behind an
 * "N earlier messages" bar. Expanding reveals them stacked oldest→newest (the
 * most recent sits just above the draft, matching how you read a thread). Each
 * message is individually clickable to expand its full body + attachments —
 * the newest starts open, older ones collapsed to a one-line preview.
 */

function fmtDate(iso: string): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  const now = new Date()
  const sameYear = d.getFullYear() === now.getFullYear()
  return d.toLocaleDateString(undefined, {
    month: 'short',
    day: 'numeric',
    ...(sameYear ? {} : { year: 'numeric' }),
    hour: 'numeric',
    minute: '2-digit',
  })
}

function fmtSize(bytes: number): string {
  if (!bytes) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function AttachmentChips({ items }: { items: ThreadAttachment[] }) {
  if (!items.length) return null
  return (
    <div className="mt-2 flex flex-wrap gap-1.5">
      {items.map(a => (
        <span
          key={a.id}
          title={`${a.name}${a.size ? ` · ${fmtSize(a.size)}` : ''}`}
          className="inline-flex max-w-[14rem] items-center gap-1.5 rounded-pill border border-line bg-canvas px-2 py-0.5 text-2xs text-ink-soft"
        >
          <Paperclip size={12} weight="bold" className="shrink-0 text-ink-muted" />
          <span className="truncate">{a.name}</span>
          {a.size ? <span className="shrink-0 text-ink-muted">{fmtSize(a.size)}</span> : null}
        </span>
      ))}
    </div>
  )
}

function TrailMessage({ msg, defaultOpen }: { msg: ThreadMessage; defaultOpen: boolean }) {
  const [open, setOpen] = useState(defaultOpen)
  const person = personFromName(msg.from.name, { email: msg.from.email, id: `tm_${msg.id}` })
  const rich = open ? sanitizeEmailHtml(msg.body_html) : ''
  const recipients = [...msg.to, ...msg.cc].map(r => r.name || r.email).filter(Boolean).join(', ')
  return (
    <div className="border-t border-line first:border-t-0">
      <button
        type="button"
        onClick={() => setOpen(o => !o)}
        aria-expanded={open}
        className="flex w-full items-start gap-2 px-3 py-2 text-left transition-colors hover:bg-bubble/50 focus:outline-none focus-visible:bg-bubble/50"
      >
        <span className="mt-0.5 shrink-0 text-ink-muted">
          {open ? <CaretDown size={12} weight="bold" /> : <CaretRight size={12} weight="bold" />}
        </span>
        <Avatar person={person} size="xs" />
        <span className="min-w-0 flex-1">
          <span className="flex items-baseline justify-between gap-2">
            <span className="truncate text-[13px] font-medium text-ink">
              {msg.from.name || msg.from.email}
            </span>
            <span className="shrink-0 text-2xs text-ink-muted">{fmtDate(msg.date)}</span>
          </span>
          {!open && (
            <span className="mt-0.5 block truncate text-2xs text-ink-muted">{msg.snippet}</span>
          )}
          {open && recipients && (
            <span className="mt-0.5 block truncate text-2xs text-ink-muted">to {recipients}</span>
          )}
        </span>
        {msg.attachments.length > 0 && (
          <Paperclip size={12} weight="bold" className="mt-1 shrink-0 text-ink-muted" />
        )}
      </button>
      {open && (
        <div className="px-3 pb-3 pl-[3.25rem]">
          {rich ? (
            // A table mail (the weekly blockers list) keeps its table: the
            // plain body runs every cell together.
            <RichBodyEditor
              id={`trail-body-${msg.id}`}
              html={rich}
              disabled
              onHtml={() => {}}
              onLinkClick={a => window.open(a.href, '_blank', 'noopener,noreferrer')}
            />
          ) : (
            <EmailBodyEditor value={msg.body} disabled onBody={() => {}} />
          )}
          <AttachmentChips items={msg.attachments} />
        </div>
      )}
    </div>
  )
}

/** "M replies since" — the conversation-lens tail (the owner's design):
 *  messages NEWER than this card's native message, collapsed
 *  below it. Expanding is user-initiated, inline. */
export function ThreadSince({ messages }: { messages: ThreadMessage[] }) {
  const [expanded, setExpanded] = useState(false)
  if (!messages.length) return null
  const n = messages.length
  return (
    <div className="border-t border-line bg-canvas/30">
      <button
        type="button"
        onClick={() => setExpanded(e => !e)}
        aria-expanded={expanded}
        className="flex w-full items-center gap-2 px-4 py-2 text-left text-2xs text-blue transition-colors hover:bg-bubble/50 focus:outline-none focus-visible:bg-bubble/50"
      >
        <Stack size={13} weight="bold" />
        <span className="font-medium">
          {expanded ? 'Hide' : 'Show'} {n} repl{n === 1 ? 'y' : 'ies'} since
        </span>
        <span className="ml-auto">
          {expanded ? <CaretDown size={12} weight="bold" /> : <CaretRight size={12} weight="bold" />}
        </span>
      </button>
      {expanded && (
        <div className="border-t border-line">
          {messages.map((m, i) => (
            <TrailMessage key={m.id} msg={m} defaultOpen={i === messages.length - 1} />
          ))}
        </div>
      )}
    </div>
  )
}

export function EmailThreadTrail({
  taskNumber,
  draftId,
  nativeId,
  onBelow,
}: {
  taskNumber: number | string
  draftId: string
  /** Conversation-lens mode: the message NATIVE to this card's position.
   *  The trail shows only messages BEFORE it; messages after it flow to
   *  `onBelow` for the card's "replies since" tail. Without it, legacy
   *  behavior: the whole chain is "earlier messages" (reply-draft cards). */
  nativeId?: string
  onBelow?: (msgs: ThreadMessage[]) => void
}) {
  const [messages, setMessages] = useState<ThreadMessage[] | null>(null)
  const [expanded, setExpanded] = useState(false)
  const mounted = useRef(true)

  useEffect(() => {
    mounted.current = true
    const ctrl = new AbortController()
    getDraftThread(taskNumber, draftId, ctrl.signal)
      .then(r => {
        if (!mounted.current) return
        const all = r.messages || []
        const idx = nativeId ? all.findIndex(m => m.id === nativeId) : -1
        setMessages(idx >= 0 ? all.slice(0, idx) : all)
        onBelow?.(idx >= 0 ? all.slice(idx + 1) : [])
      })
      .catch(() => {
        if (mounted.current) setMessages([])
      })
    return () => {
      mounted.current = false
      ctrl.abort()
    }
    // onBelow intentionally excluded: parent passes a state setter.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskNumber, draftId, nativeId])

  if (!messages || messages.length === 0) return null

  const n = messages.length
  // Newest nearest the draft (bottom); the newest opens by default once shown.
  const lastIdx = n - 1

  return (
    <div className="border-b border-line bg-canvas/30">
      <button
        type="button"
        onClick={() => setExpanded(e => !e)}
        aria-expanded={expanded}
        className="flex w-full items-center gap-2 px-4 py-2 text-left text-2xs text-ink-soft transition-colors hover:bg-bubble/50 focus:outline-none focus-visible:bg-bubble/50"
      >
        <Stack size={13} weight="bold" className="text-ink-muted" />
        <span className="font-medium">
          {expanded ? 'Hide' : 'Show'} {n} earlier message{n === 1 ? '' : 's'}
        </span>
        <span className="ml-auto text-ink-muted">
          {expanded ? <CaretDown size={12} weight="bold" /> : <CaretRight size={12} weight="bold" />}
        </span>
      </button>
      {expanded && (
        <div className="border-t border-line">
          {messages.map((m, i) => (
            <TrailMessage key={m.id} msg={m} defaultOpen={i === lastIdx} />
          ))}
        </div>
      )}
    </div>
  )
}
