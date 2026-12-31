import clsx from 'clsx'
import { createContext, useContext, useEffect, useState } from 'react'
import { Link as RouterLink } from 'react-router-dom'
import {
  File as FileIcon,
  Alarm as AlarmIcon,
  Globe as GlobeIcon,
  ThumbsUp as ThumbsUpIcon,
  ThumbsDown as ThumbsDownIcon,
  DotsThree as DotsThreeIcon,
  DownloadSimple as DownloadIcon,
} from '@phosphor-icons/react'
import { Avatar, NeoAvatar } from './Avatar'
import { ContactChip } from './ContactPopover'
import { Lightbox } from './Lightbox'
import { SpeakButton } from './SpeakButton'
import { ReactionTrigger, ReactionPills } from './ReactionPicker'
import { EditTrigger, MessageEditor, EditedMarker, EditHistory, type MessageVersion } from './MessageEdit'
import {
  stableAttachmentSrc,
  getAttachmentShares,
  shareAttachmentPublic,
  unshareAttachmentPublic,
  updateSettings,
  type ReactionSummary,
  type FeedbackSummary,
} from '../lib/api'
import type { Person, AvatarColor } from '../lib/people'
import { attachmentDownloadHref } from '../lib/attachmentUrl'

import { assistantName } from '../lib/brand'
import { useCollapseReminders, cacheCollapseReminders } from '../lib/collapseReminders'
import { HeaderPopover, usePopoverAnchor } from './HeaderPopover'
import { AttachmentImage } from './AttachmentImage'
/** Shared by every reactable bubble. Reacting is the meta-row trigger on
 *  every surface — there is deliberately no long-press path, so holding a
 *  bubble selects its text instead. */
type Reactable = {
  /** data-mid of this row — the message id reactions attach to. */
  messageId?: string
  reactions?: ReactionSummary[]
  onToggleReaction?: (emoji: string) => void
}

export type Attachment = { name: string; url: string; public?: boolean }

/** Thumbs up/down on a Neo message (the debugging widget): one tap records
 *  the viewer's verdict, tapping the same thumb again clears it. Rendered in
 *  the footer row of Neo bubbles only — feedback is about Neo's replies. */
function FeedbackButtons({
  feedback,
  onFeedback,
}: {
  feedback?: FeedbackSummary[]
  onFeedback: (verdict: 'up' | 'down') => void
}) {
  const mine = feedback?.find(f => f.mine)?.verdict ?? null
  const btn = (verdict: 'up' | 'down') => {
    const active = mine === verdict
    const Icon = verdict === 'up' ? ThumbsUpIcon : ThumbsDownIcon
    const others = (feedback ?? []).filter(f => f.verdict === verdict && !f.mine)
    return (
      <button
        type="button"
        aria-pressed={active}
        aria-label={verdict === 'up' ? 'Good response' : 'Bad response'}
        title={
          (verdict === 'up' ? 'Good response' : 'Bad response') +
          (others.length ? ` — also ${others.map(f => f.rater).join(', ')}` : '')
        }
        onClick={() => onFeedback(verdict)}
        className={clsx(
          'flex h-5 w-5 items-center justify-center rounded-md transition-colors hover:bg-sage-soft focus:outline-none focus-visible:ring-2 focus-visible:ring-sage',
          active ? 'text-ink' : 'text-ink-muted',
        )}
      >
        <Icon size={13} weight={active ? 'fill' : 'regular'} />
        {others.length > 0 && (
          <span className="ml-0.5 text-2xs tnum">{others.length + (active ? 1 : 0)}</span>
        )}
      </button>
    )
  }
  return (
    <span className="inline-flex items-center">
      {btn('up')}
      {btn('down')}
    </span>
  )
}

/** Task number + filename of a task-attachment URL, or null. */
function attachmentRef(url: string): { task: number; file: string } | null {
  const m = /\/api\/tasks\/(\d+)\/attachments\/([^?#]+)/.exec(url)
  if (!m) return null
  try {
    return { task: Number(m[1]), file: decodeURIComponent(m[2]) }
  } catch {
    return null
  }
}

/** Whether the viewer may change link-sharing on a task's files — one GET per
 *  task per page load, shared by every tile in the thread. */
const shareAccess = new Map<number, Promise<boolean>>()
function canManageShares(task: number): Promise<boolean> {
  let p = shareAccess.get(task)
  if (!p) {
    p = getAttachmentShares(task).then(r => !!r.can_manage).catch(() => false)
    shareAccess.set(task, p)
  }
  return p
}

/** "Anyone with link" toggle on an attachment tile. Files are
 *  login-gated to thread members by default; turning this on mints a public
 *  link (copied to the clipboard), turning it off revokes every such link.
 *  Rendered only for the task owner / a super admin. */
function PublicLinkToggle({ att }: { att: Attachment }) {
  const ref = attachmentRef(att.url)
  const [canManage, setCanManage] = useState(false)
  const [isPublic, setIsPublic] = useState(!!att.public)
  const [busy, setBusy] = useState(false)
  useEffect(() => setIsPublic(!!att.public), [att.public])
  useEffect(() => {
    let live = true
    if (ref) canManageShares(ref.task).then(ok => { if (live) setCanManage(ok) })
    return () => { live = false }
  }, [ref?.task])
  if (!ref || !canManage) return null
  const toggle = async (e: React.MouseEvent) => {
    e.preventDefault()
    e.stopPropagation()
    if (busy) return
    setBusy(true)
    try {
      if (isPublic) {
        await unshareAttachmentPublic(ref.task, ref.file)
        setIsPublic(false)
      } else {
        const r = await shareAttachmentPublic(ref.task, ref.file)
        setIsPublic(true)
        try { await navigator.clipboard?.writeText(r.url) } catch { /* optional */ }
      }
    } catch {
      /* leave the state as it was; the server refused */
    } finally {
      setBusy(false)
    }
  }
  return (
    <button
      type="button"
      onClick={toggle}
      disabled={busy}
      aria-pressed={isPublic}
      title={isPublic
        ? 'Anyone with the link can open this file. Click to restrict to thread members.'
        : 'Only thread members can open this file. Click to let anyone with the link open it (link copied).'}
      className={clsx(
        'inline-flex items-center gap-1 rounded-pill border px-2 py-0.5 text-2xs shadow-soft focus:outline-none focus-visible:ring-2 focus-visible:ring-sage',
        isPublic ? 'border-sage bg-paper text-ink' : 'border-line bg-paper text-ink-muted',
      )}
    >
      <GlobeIcon size={12} weight={isPublic ? 'fill' : 'regular'} />
      <span>{isPublic ? 'Anyone with link' : 'Members only'}</span>
    </button>
  )
}

const IMAGE_EXTS = ['png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'heic']

function isImage(name: string): boolean {
  const ext = name.split('.').pop()?.toLowerCase() ?? ''
  return IMAGE_EXTS.includes(ext)
}

/** Attachment strip shown beneath a user message's text: image files render as
 *  a small thumbnail that opens the IN-APP viewer (Lightbox) on a tap, with a
 *  corner Download button; everything else renders as a file chip that
 *  downloads (url?download=1).
 *
 *  Why not a new tab: in the iOS app a target=_blank
 *  tap leaves the WebView for Safari, whose cookie jar is NOT the app's. It
 *  may hold a different Neo account, which got raw {"error":"not_found"}. The
 *  viewer reuses the bytes already loaded under the app's own session. The
 *  href stays real, so modifier/middle-click and long-press still offer the
 *  file itself. */
export function MessageAttachments({ attachments }: { attachments: Attachment[] }) {
  const [viewing, setViewing] = useState<Attachment | null>(null)
  if (!attachments.length) return null
  return (
    <div className="mt-2 flex flex-wrap gap-2">
      {attachments.map(a => (
        <div key={a.url} className="flex flex-col items-start gap-1">
        {isImage(a.name) ? (
          <div className="group/att relative">
          <a
            href={a.url}
            target="_blank"
            rel="noreferrer"
            title={a.name}
            data-testid="attachment-thumb"
            onClick={e => {
              // Modifier / middle click keeps the browser default (new tab).
              if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
              e.preventDefault()
              setViewing(a)
            }}
            className="block h-20 w-20 overflow-hidden rounded-card border border-line bg-paper shadow-soft transition-shadow hover:shadow-lift focus:outline-none focus-visible:ring-2 focus-visible:ring-sage"
          >
            {/* stableAttachmentSrc: drop the per-fetch ?sig so the browser
                image cache hits across tab switches (href keeps the sig). */}
            <AttachmentImage
              src={stableAttachmentSrc(a.url)}
              alt={a.name}
              className="h-full w-full object-cover"
              loading="lazy"
              decoding="async"
              compact
              fallbackClassName="h-full w-full !rounded-none !border-0"
            />
          </a>
          {/* Hover download: the thumbnail only ever opened. */}
          <a
            href={attachmentDownloadHref(a.url) ?? `${a.url}${a.url.includes('?') ? '&' : '?'}download=1`}
            download={a.name}
            aria-label={`Download ${a.name}`}
            title={`Download ${a.name}`}
            data-testid="attachment-download"
            data-no-link-menu=""
            className="absolute bottom-1 right-1 inline-flex h-6 w-6 items-center justify-center rounded-pill bg-black/60 text-white opacity-0 shadow-soft transition-opacity focus:outline-none focus-visible:opacity-100 focus-visible:ring-2 focus-visible:ring-white group-hover/att:opacity-100 [@media(hover:none)]:opacity-100"
          >
            <DownloadIcon size={13} weight="bold" />
          </a>
          </div>
        ) : (
          <a
            href={`${a.url}${a.url.includes('?') ? '&' : '?'}download=1`}
            title={a.name}
            className="inline-flex max-w-[16rem] items-center gap-1.5 rounded-pill border border-line bg-paper py-1 pl-2 pr-3 text-xs text-ink-soft shadow-soft transition-shadow hover:shadow-lift focus:outline-none focus-visible:ring-2 focus-visible:ring-sage"
          >
            <FileIcon size={14} weight="duotone" className="shrink-0 text-ink-muted" />
            <span className="truncate">{a.name}</span>
          </a>
        )}
        <PublicLinkToggle att={a} />
        </div>
      ))}
      {viewing && (
        <Lightbox
          src={stableAttachmentSrc(viewing.url)}
          alt={viewing.name}
          downloadUrl={viewing.url}
          onClose={() => setViewing(null)}
        />
      )}
    </div>
  )
}

/** Border colors that mirror the user's avatar color — adds brand presence
 *  to the bubble without fighting the neutral palette. */
const BORDER_BY_COLOR: Record<AvatarColor, string> = {
  red:    '!border-l-red',
  orange: '!border-l-orange',
  yellow: '!border-l-yellow',
  green:  '!border-l-green',
  blue:   '!border-l-blue',
  purple: '!border-l-purple',
  pink:   '!border-l-pink',
  echo:   '!border-l-echo',
}

/** Editing props for the viewer's own message. Omit `onEdit` and
 *  the bubble is read-only; `edits` alone still shows the "edited" marker. */
type Editable = {
  /** The plain text the editor opens with (what the person typed). */
  editText?: string
  onEdit?: (text: string) => Promise<void>
  editedAt?: number
  /** Prior versions, oldest first. */
  edits?: MessageVersion[]
}

/** Reactions + thumbs live UNDER a message, not in its header:
 *  pills, the add-reaction button and Neo's 👍/👎 sit in one
 *  row at the bottom of the bubble. */
function MessageFooter({ end, children }: { end?: boolean; children: React.ReactNode }) {
  return (
    <div
      className={clsx(
        'mt-1 flex flex-wrap items-center gap-1.5 text-ink-muted',
        end && 'justify-end',
      )}
      data-testid="message-footer"
    >
      {children}
    </div>
  )
}

export function UserMessage({
  person,
  time,
  source,
  children,
  attachments,
  messageId,
  reactions,
  onToggleReaction,
  editText,
  onEdit,
  editedAt,
  edits,
}: {
  person: Person
  time: string
  source?: string
  children: React.ReactNode
  attachments?: Attachment[]
} & Reactable & Editable) {
  const [editing, setEditing] = useState(false)
  const [showHistory, setShowHistory] = useState(false)
  const edited = !!(edits && edits.length > 0)
  const canEdit = !!onEdit && editText != null
  return (
    <div className="flex min-w-0 items-start justify-end gap-3 px-4 sm:px-8">
      <div className="flex min-w-0 max-w-[36rem] flex-col items-end">
        <div className="mb-1 flex items-center gap-2 text-2xs text-ink-muted">
          <span className="font-medium text-ink-soft">{person.name}</span>
          {time && (
            <>
              <span aria-hidden="true">·</span>
              <span className="tnum">{time}</span>
            </>
          )}
          {source && (
            <>
              <span aria-hidden="true">·</span>
              <span className="uppercase tracking-wide">{source}</span>
            </>
          )}
          {edited && (
            <>
              <span aria-hidden="true">·</span>
              <EditedMarker
                editedAt={editedAt}
                open={showHistory}
                onToggle={() => setShowHistory(v => !v)}
              />
            </>
          )}
          {canEdit && !editing && <EditTrigger onClick={() => setEditing(true)} />}
        </div>
        <div
          className={clsx(
            'chat-bubble min-w-0 max-w-full rounded-card rounded-tr-sm bg-bubble px-4 py-2.5 text-ink',
            'border-l-[3px]',
            BORDER_BY_COLOR[person.color],
          )}
        >
          {editing && canEdit ? (
            <MessageEditor
              initial={editText!}
              onCancel={() => setEditing(false)}
              onSave={async text => {
                await onEdit!(text)
                setEditing(false)
              }}
            />
          ) : (
            <div className="min-w-0 text-[15.5px] leading-[1.62] tracking-[-0.004em]">{children}</div>
          )}
          {attachments && attachments.length > 0 && (
            <MessageAttachments attachments={attachments} />
          )}
        </div>
        {edited && showHistory && <EditHistory versions={edits!} />}
        {onToggleReaction && (
          <MessageFooter end>
            {onToggleReaction && (
              <ReactionPills reactions={reactions} onToggle={onToggleReaction} className="" />
            )}
            {messageId && onToggleReaction && <ReactionTrigger onPick={onToggleReaction} />}
          </MessageFooter>
        )}
      </div>
      <Avatar person={person} size="md" />
    </div>
  )
}

export function NeoMessage({
  time,
  source,
  children,
  serif,
  speakText,
  speakId,
  messageId,
  reactions,
  onToggleReaction,
  feedback,
  onFeedback,
}: {
  time: string
  source?: string
  children: React.ReactNode
  serif?: boolean
  /** Raw message text — when present, the meta row grows a play button that
   *  reads the message aloud (POST /api/tts, the phone agent's voice). */
  speakText?: string
  /** This row's data-mid. Inside a thread it turns the play button into the
   *  hands-free transport for THIS message (see SpeakButton). */
  speakId?: string
  /** Thumbs feedback rows on this message; present only on live threads. */
  feedback?: FeedbackSummary[]
  /** When set, the meta row grows 👍/👎 buttons that record the viewer's
   *  verdict on THIS Neo reply (the debugging widget). */
  onFeedback?: (verdict: 'up' | 'down') => void
} & Reactable) {
  return (
    <div className="flex min-w-0 items-start gap-3 px-4 sm:px-8">
      <NeoAvatar size="md" />
      <div className="flex min-w-0 max-w-[40rem] flex-col">
        <div className="mb-1 flex items-center gap-2 text-2xs text-ink-muted">
          <span className="font-medium text-ink-soft">{assistantName()}</span>
          {time && (
            <>
              <span aria-hidden="true">·</span>
              <span className="tnum">{time}</span>
            </>
          )}
          {source && (
            <>
              <span aria-hidden="true">·</span>
              <span className="uppercase tracking-wide">{source}</span>
            </>
          )}
          {speakText && speakText.trim() && <SpeakButton text={speakText} messageId={speakId} />}
        </div>
        <div
          className={clsx(
            'min-w-0 text-ink',
            serif ? 'font-serif text-[16.5px] leading-[1.55]' : 'text-[15.5px] leading-[1.62] tracking-[-0.004em]',
          )}
        >
          {children}
        </div>
        {(onToggleReaction || (messageId && onFeedback)) && (
          <MessageFooter>
            {onToggleReaction && (
              <ReactionPills reactions={reactions} onToggle={onToggleReaction} className="" />
            )}
            {messageId && onToggleReaction && <ReactionTrigger onPick={onToggleReaction} />}
            {messageId && onFeedback && (
              <FeedbackButtons feedback={feedback} onFeedback={onFeedback} />
            )}
          </MessageFooter>
        )}
      </div>
    </div>
  )
}

/** A fired reminder: Neo's own scheduled ping, landing in the thread so the
 *  turn Neo then runs has something to answer. It is deliberately NOT a chat
 *  bubble — neither the user's (it isn't their words: that misattribution is
 *  the bug this fixes) nor Neo's (Neo didn't decide to say it now). It's a
 *  slim chip that reads as the clock going off, with Neo's reply beneath it.
 */
export function ReminderMessage({
  time,
  speakText,
  label,
  children,
}: {
  time: string
  /** Chip label; defaults to "<Neo> reminder". An edit wake
   *  passes "noticed an edit". */
  label?: string
  /** Raw reminder text — when present, the chip grows a play button. Hands-free
   *  auto-playback skips reminders on purpose (lib/speakable), so this is a
   *  plain one-off play/stop (no messageId): tapping it is the ONLY way this
   *  text gets read aloud. */
  speakText?: string
  children: React.ReactNode
}) {
  // COLLAPSE REMINDERS (icon-only): with the
  // setting on (default), EVERY fired reminder shows as a small alarm icon
  // and nothing else. Tapping it opens the full chip; "Show less" folds it
  // back to the icon. Setting off = the full chip, as before.
  const collapseSetting = useCollapseReminders()
  // Inside an OPENED group of back-to-back reminders, each one shows in full.
  const inOpenGroup = useContext(ReminderGroupOpen)
  // null = follow the setting; true/false = this chip was toggled by hand.
  const [override, setOverride] = useState<boolean | null>(null)
  const collapsed = override == null ? (collapseSetting && !inOpenGroup) : !override
  const setExpanded = (v: boolean) => setOverride(v)
  const name = label ?? `${assistantName()} reminder`
  if (collapsed) {
    return (
      <div className="px-4 sm:px-8">
        <div className="mx-auto max-w-[40rem]">
          <button
            type="button"
            onClick={() => setExpanded(true)}
            aria-expanded={false}
            aria-label={`Show ${name}${time ? ` from ${time}` : ''}`}
            title={time ? `${name} · ${time}` : name}
            data-testid="reminder-collapsed"
            className="grid size-7 place-items-center rounded-full border border-line bg-paper/70 text-amber hover:bg-bubble"
          >
            <AlarmIcon size={14} weight="duotone" aria-hidden="true" />
          </button>
        </div>
      </div>
    )
  }
  return (
    <div className="px-4 sm:px-8">
      <div className="mx-auto max-w-[40rem]">
        <div className="inline-flex max-w-full items-start gap-2 rounded-card border border-line bg-paper/70 px-3 py-2">
          <AlarmIcon
            size={14}
            weight="duotone"
            className="mt-[3px] shrink-0 text-amber"
            aria-hidden="true"
          />
          <div className="min-w-0">
            <div className="mb-0.5 flex items-center gap-1.5 text-2xs text-ink-muted">
              <span className="font-medium text-ink-soft">{name}</span>
              {time && (
                <>
                  <span aria-hidden="true">·</span>
                  <span className="tnum">{time}</span>
                </>
              )}
              {speakText && speakText.trim() && <SpeakButton text={speakText} />}
              <ReminderMenu
                collapseByDefault={collapseSetting}
                canToggle={true}
                expanded={true}
                onToggle={() => setExpanded(false)}
                onDefaultFlipped={() => setOverride(null)}
              />
            </div>
            <div className="min-w-0 text-[14.5px] leading-[1.55] text-ink">{children}</div>
            <button
              type="button"
              onClick={() => setExpanded(false)}
              aria-expanded={true}
              className="mt-0.5 text-2xs font-medium text-ink-muted hover:text-ink"
            >
              Show less
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}

/** The reminder chip's ⋯ menu: collapse/expand THIS one, and the
 *  account-wide "Collapse reminders by default" switch (same setting as
 *  Settings → Threads → Reminders). */
function ReminderMenu({ collapseByDefault, canToggle, expanded, onToggle, onDefaultFlipped }: {
  collapseByDefault: boolean
  canToggle: boolean
  expanded: boolean
  onToggle: () => void
  /** The new default applies to THIS chip too, dropping any by-hand toggle. */
  onDefaultFlipped: () => void
}) {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const flipDefault = async () => {
    if (busy) return
    const next = !collapseByDefault
    setBusy(true)
    onDefaultFlipped()
    cacheCollapseReminders(next)          // optimistic: every chip reflows now
    try {
      const r = await updateSettings({ collapse_reminders: next })
      cacheCollapseReminders(r.settings.collapse_reminders !== false)
    } catch {
      cacheCollapseReminders(!next)
    } finally {
      setBusy(false)
      setOpen(false)
    }
  }
  const { btnRef, rect } = usePopoverAnchor(open)
  // Portalled + clamped to the viewport (an
  // absolute menu ran off the right edge on a phone and got cut off).
  return (
    <span className="relative">
      <button
        ref={btnRef}
        type="button"
        aria-label="Reminder options"
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen(o => !o)}
        className="grid size-5 place-items-center rounded text-ink-muted hover:bg-bubble hover:text-ink"
      >
        <DotsThreeIcon size={14} weight="bold" />
      </button>
      <HeaderPopover
        open={open}
        rect={rect}
        onClose={() => setOpen(false)}
        fill={false}
        placement="auto"
        role="menu"
        label="Reminder options"
        className="w-60 py-1 text-[13px] text-ink"
      >
        {canToggle && (
          <button type="button" role="menuitem" className="px-3 py-2 text-left hover:bg-bubble"
            onClick={() => { onToggle(); setOpen(false) }}>
            {expanded ? 'Collapse this reminder' : 'Show full reminder'}
          </button>
        )}
        <button type="button" role="menuitemcheckbox" aria-checked={collapseByDefault} disabled={busy}
          className="flex items-center justify-between gap-2 px-3 py-2 text-left hover:bg-bubble"
          onClick={() => void flipDefault()}>
          <span>Collapse reminders by default</span>
          <span className={clsx('text-2xs font-semibold', collapseByDefault ? 'text-echo' : 'text-ink-muted')}>
            {collapseByDefault ? 'On' : 'Off'}
          </span>
        </button>
      </HeaderPopover>
    </span>
  )
}

/** Set by an opened ReminderGroup so each reminder inside shows in full. */
const ReminderGroupOpen = createContext(false)

/** BACK-TO-BACK REMINDERS ARE ONE ICON. With the collapse setting on, a run of 2+
 *  reminders renders as ONE alarm icon with a count; tapping it opens every
 *  reminder in the run, and "Show less" folds the run back to the one icon.
 *  Setting off = each reminder renders on its own, as before. */
export function ReminderGroup({ count, firstTime, lastTime, children }: {
  count: number
  firstTime?: string
  lastTime?: string
  children: React.ReactNode
}) {
  const collapseSetting = useCollapseReminders()
  const [open, setOpen] = useState(false)
  if (!collapseSetting) return <>{children}</>
  const span = firstTime && lastTime && firstTime !== lastTime ? `${firstTime} to ${lastTime}` : (firstTime || lastTime || '')
  const label = `${count} ${assistantName()} reminders`
  if (!open) {
    return (
      <div className="px-4 sm:px-8">
        <div className="mx-auto max-w-[40rem]">
          <button
            type="button"
            onClick={() => setOpen(true)}
            aria-expanded={false}
            aria-label={`Show ${label}${span ? `, ${span}` : ''}`}
            title={span ? `${label} · ${span}` : label}
            data-testid="reminder-group-collapsed"
            className="inline-flex h-7 items-center gap-1 rounded-full border border-line bg-paper/70 pl-1.5 pr-2 text-amber hover:bg-bubble"
          >
            <AlarmIcon size={14} weight="duotone" aria-hidden="true" />
            <span className="tnum text-2xs font-semibold text-ink-soft">{count}</span>
          </button>
        </div>
      </div>
    )
  }
  return (
    <div data-testid="reminder-group-open">
      <ReminderGroupOpen.Provider value={true}>
        <div className="flex flex-col gap-1.5">{children}</div>
      </ReminderGroupOpen.Provider>
      <div className="px-4 sm:px-8">
        <div className="mx-auto max-w-[40rem]">
          <button
            type="button"
            onClick={() => setOpen(false)}
            aria-expanded={true}
            className="mt-0.5 text-2xs font-medium text-ink-muted hover:text-ink"
          >
            Show less ({count} reminders)
          </button>
        </div>
      </div>
    </div>
  )
}

/** One line of plain text from a reminder's markdown, for the collapsed chip. */
export function reminderPreview(md: string): string {
  return md
    .replace(/`{1,3}/g, '')
    .replace(/\*\*|__|~~/g, '')
    .replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/^\s*(?:[-*]|\d+\.|#+)\s+/gm, '')
    .replace(/\s+/g, ' ')
    .trim()
}

/** Worth collapsing: more than one line, or too long to fit on one. */
export function isLongReminder(md: string): boolean {
  const t = md.trim()
  return t.includes('\n') || t.length > 80
}

export function ParticipantMessage({
  person,
  time,
  source,
  children,
  attachments,
  messageId,
  reactions,
  onToggleReaction,
  nameLink,
}: {
  person: Person
  time: string
  source?: string
  children: React.ReactNode
  attachments?: Attachment[]
  /** When the "participant" is another task's agent, the route to that task
   *  (e.g. "/tasks/3763") — the name renders as a link that opens it. */
  nameLink?: string
} & Reactable) {
  return (
    <div className="flex min-w-0 items-start gap-3 px-4 sm:px-8">
      <Avatar person={person} size="md" />
      <div className="flex min-w-0 max-w-[36rem] flex-col">
        <div className="mb-1 flex items-center gap-2 text-2xs text-ink-muted">
          {nameLink ? (
            <RouterLink
              to={nameLink}
              className="font-medium text-ink-soft underline decoration-line underline-offset-2 hover:text-ink"
            >
              {person.name}
            </RouterLink>
          ) : (
          <ContactChip label={person.name} email={person.email || undefined}>
            <span className="font-medium text-ink-soft">{person.name}</span>
          </ContactChip>
          )}
          {time && (
            <>
              <span aria-hidden="true">·</span>
              <span className="tnum">{time}</span>
            </>
          )}
          {source && (
            <>
              <span aria-hidden="true">·</span>
              <span className="uppercase tracking-wide">{source}</span>
            </>
          )}
        </div>
        <div
          className={clsx(
            'chat-bubble min-w-0 max-w-full rounded-card rounded-tl-sm border border-line bg-paper px-4 py-2.5 text-ink',
            'border-l-[3px]',
            BORDER_BY_COLOR[person.color],
          )}
        >
          <div className="min-w-0 text-[15.5px] leading-[1.62] tracking-[-0.004em]">{children}</div>
          {attachments && attachments.length > 0 && (
            <MessageAttachments attachments={attachments} />
          )}
        </div>
        {onToggleReaction && (
          <MessageFooter>
            {onToggleReaction && (
              <ReactionPills reactions={reactions} onToggle={onToggleReaction} className="" />
            )}
            {messageId && onToggleReaction && <ReactionTrigger onPick={onToggleReaction} />}
          </MessageFooter>
        )}
      </div>
    </div>
  )
}
