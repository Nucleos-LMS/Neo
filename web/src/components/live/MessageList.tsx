import type { Msg, SecretMeta, DraftSendSnapshot } from '../../lib/api'
import { PilotNeedsYouAction } from './BrowserHeaderButton'
import { parsePilotNeedsHuman } from '../../lib/browserPane'
import { messagePinId } from '../../lib/api'
import type { Person } from '../../lib/people'
import { UserMessage, NeoMessage, ParticipantMessage, ReminderMessage, ReminderGroup } from '../MessageBubble'
import { ContactChip } from '../ContactPopover'
import { Markdown } from '../Markdown'
import { ToolCall, ToolCallGroup } from '../ToolCall'
import { ToolSummary, parseToolSummary } from '../ToolSummary'
import { ToolsUsed } from '../ToolsUsed'
import { DraftCardContainer } from './DraftCard'
import { ActionConfirmCard } from './ActionConfirmCard'
import { ConnectCard } from './ConnectCard'
import { SecretCard } from './SecretCard'
import { OtpCard } from './OtpCard'
import { PaneWallCard } from './PaneWallCard'
import { BrowserRunCard } from './BrowserRunCard'
import { ThreadCard } from './ThreadCard'
import { AppCard } from './AppCard'
import { CallSummary } from './CallSummary'
import { TaskRefCard, taskRefsIn } from './TaskRefCard'
import { Pinnable } from './Pinnable'
import { CURRENT_USER, personFromName, sourceLabel, fmtMsgTime } from '../../lib/live'
import { assistantName } from '../../lib/brand'
import { isOwnerMsg } from '../../lib/legacyNames'

/**
 * Renders the API's message stream using the mock's visual components.
 * Consecutive tool_call rows are collapsed into a single ToolCallGroup
 * (the mock's "Show N tool activities" toggle) to keep the thread quiet.
 */
export function MessageList({
  taskNumber,
  messages,
  onSendDraft,
  onDiscardDraft,
  onConfirmAction,
  onDismissAction,
  onToggleReaction,
  onSetFeedback,
  onEditMessage,
  currentUser = CURRENT_USER,
}: {
  taskNumber: number | string
  messages: Msg[]
  onSendDraft: (draftId: string, snapshot?: DraftSendSnapshot) => Promise<void>
  onDiscardDraft?: (draftId: string) => Promise<void>
  onConfirmAction: (actionId: string) => Promise<void>
  onDismissAction?: (actionId: string) => Promise<void>
  /** Toggle the viewer's reaction on a message. Omit to disable reactions
   *  entirely (e.g. a read-only share view). */
  onToggleReaction?: (messageId: string, emoji: string) => void
  /** Record the viewer's thumbs verdict on a Neo message. Omit to hide the
   *  feedback buttons (e.g. a read-only share view). */
  onSetFeedback?: (messageId: string, verdict: 'up' | 'down') => void
  /** Save an edit to the viewer's OWN message. Omit to make every
   *  bubble read-only (e.g. a read-only share view). Rejects on failure so
   *  the editor stays open with the error. */
  onEditMessage?: (messageId: string, text: string) => Promise<void>
  /** The signed-in user, for labeling their own messages (defaults to a
   *  generic "You" until the app resolves the real identity). */
  currentUser?: Person
}) {
  const blocks: React.ReactNode[] = []
  let i = 0
  while (i < messages.length) {
    const m = messages[i]
    if (m.kind === 'tool_call') {
      // Gather the consecutive run of tool calls.
      const run: Msg[] = []
      while (i < messages.length && messages[i].kind === 'tool_call') {
        run.push(messages[i])
        i++
      }
      blocks.push(
        // data-mid: stable per-block DOM identity, used by the chat page to
        // anchor scroll restoration to a MESSAGE (pixel offsets are useless —
        // lazy images make scrollHeight differ on every remount).
        <div key={`tools-${run[0].id}`} data-mid={`tools-${run[0].id}`}>
          <ToolCallGroup>
            {run.map(tc => (
              <ToolCall
                key={tc.id}
                name={tc.tool_name ?? 'tool'}
                summary={toolSummary(tc)}
                detail={toolDetail(tc)}
              />
            ))}
          </ToolCallGroup>
        </div>,
      )
      continue
    }

    // Back-to-back reminders fold into ONE icon. A message that
    // renders nothing (frames only) between them doesn't break the run.
    if (isReminderRow(m)) {
      const run: Msg[] = []
      let j = i
      while (j < messages.length) {
        const r = messages[j]
        if (isReminderRow(r)) { run.push(r); j++; continue }
        if ((r.kind === 'message' || r.kind === 'progress') && withoutRecordingFrames(r.body ?? '') === null) { j++; continue }
        break
      }
      if (run.length >= 2) {
        blocks.push(
          <div key={`reminders-${run[0].id}`} data-mid={`reminders-${run[0].id}`}>
            <ReminderGroup
              count={run.length}
              firstTime={fmtMsgTime(run[0].created_at)}
              lastTime={fmtMsgTime(run[run.length - 1].created_at)}
            >
              {run.map(r => (
                <div key={r.id} data-mid={String(r.id)}>
                  {renderMessage(
                    taskNumber, r, onSendDraft, onDiscardDraft, onConfirmAction,
                    onDismissAction, currentUser, onToggleReaction, onSetFeedback,
                    onEditMessage,
                  )}
                </div>
              ))}
            </ReminderGroup>
          </div>,
        )
        i = j
        continue
      }
    }

    const rendered = renderMessage(
      taskNumber, m, onSendDraft, onDiscardDraft, onConfirmAction,
      onDismissAction, currentUser, onToggleReaction, onSetFeedback,
      onEditMessage,
    )
    if (rendered !== null) {
      blocks.push(
        <div key={m.id} data-mid={String(m.id)}>{rendered}</div>,
      )
    }
    i++
  }
  return <>{blocks}</>
}

/** A fired reminder row that actually renders a chip. */
function isReminderRow(m: Msg): boolean {
  return (m.kind === 'message' || m.kind === 'progress') && !!m.is_reminder
    && withoutRecordingFrames(m.body ?? '') !== null
}

/** A recorder frame embed: ![bw_<run>_00087.jpg](/api/tasks/N/attachments/...).
 *
 * THE RECORDING IS THE PLAYER, NOT A PILE OF PHOTOS. The
 * server no longer posts frames as files, but threads that already ran (one
 * long sign-in thread: dozens of inline images) still carry them,
 * and nothing rewrites history. So the renderer drops them too — the same
 * naming rule as `browser_recorder.is_recording_artifact`, which is a
 * filename convention rather than shared code, hence the duplicate regex.
 */
const FRAME_EMBED = /^!\[bw_.+?_\d{5}\.jpe?g\]\([^)]*\)\s*$/i

/** A progress-card feed link: [progress-job-<name>.json](/api/tasks/N/...).
 *  Feeds are what the progress card polls, not deliverables (user sweep,
 *  Eight of them listed under "Files from this turn"). The
 *  server stopped posting them; old threads still carry the links. */
const FEED_LINK = /^!?\[progress-[^\]]*\.json\]\([^)]*\)\s*$/i

/** Body with recorder-frame embeds removed; null when nothing else remains
 *  (an all-frames "📎 Files from this turn" message shouldn't render at all). */
export function withoutRecordingFrames(body: string): string | null {
  if (!body.includes('](') || !(/bw_.+?_\d{5}\.jpe?g/i.test(body) || /\[progress-[^\]]*\.json\]/i.test(body))) return body
  const kept = body
    .split('\n')
    .filter(line => !FRAME_EMBED.test(line.trim()) && !FEED_LINK.test(line.trim()))
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
  // Only the backstop's own header left over? Then the message was frames.
  if (!kept || /^📎 Files from this turn:?$/.test(kept)) return null
  return kept
}



/** "⏰ **Reminder:** send the Acme notes" → "send the Acme notes". The chip
 *  already says what this is, so the prefix would just be said twice. */
function stripReminderPrefix(body: string): string {
  return body
    .replace(/^\s*⏰\s*\*\*Reminder:\*\*\s*/, '')
    .replace(EDIT_WAKE_PREFIX, '')
    .trim() || body
}

/** A turn Neo started because a message was edited (
 *  neo/core/message_edits.WAKE_PREFIX). Same chip as a reminder. */
const EDIT_WAKE_PREFIX = /^\s*✏️\s*\*\*Message edited:\*\*\s*/
function isEditWake(body: string): boolean {
  return EDIT_WAKE_PREFIX.test(body)
}

/** PIN ANYTHING: any message, any card. Cards already wrap in Pinnable below;
 *  a plain chat message pins by its saved row id ("msg:<id>"). A row still in
 *  flight (no numeric id yet) has nothing to point at, so it gets no pin. */
function renderMessage(
  taskNumber: number | string,
  m: Msg,
  ...rest: RenderRest
): React.ReactNode {
  const inner = renderMessageInner(taskNumber, m, ...rest)
  // A Pane Pilot stop that needs the human carries its own one-tap way into
  // the browser — never dependent on the model emitting a card.
  const pilot = m.kind === 'message' && inner !== null ? parsePilotNeedsHuman(m.body) : null
  const node = pilot ? (
    <>
      {inner}
      <PilotNeedsYouAction taskNumber={Number(taskNumber)} ask={pilot.ask} url={pilot.url} tab={pilot.tab} />
    </>
  ) : inner
  if (m.kind !== 'message' || node === null || !/^\d+$/.test(String(m.id ?? ''))) return node
  return (
    <Pinnable
      taskNumber={taskNumber}
      cardId={messagePinId(String(m.id))}
      what="message"
      side={isOwnerMsg(m) ? 'left' : 'right'}
    >
      {node}
    </Pinnable>
  )
}

type RenderRest = [
  onSendDraft: (draftId: string, snapshot?: DraftSendSnapshot) => Promise<void>,
  onDiscardDraft: ((draftId: string) => Promise<void>) | undefined,
  onConfirmAction: (actionId: string) => Promise<void>,
  onDismissAction: ((actionId: string) => Promise<void>) | undefined,
  currentUser: Person,
  onToggleReaction?: (messageId: string, emoji: string) => void,
  onSetFeedback?: (messageId: string, verdict: 'up' | 'down') => void,
  onEditMessage?: (messageId: string, text: string) => Promise<void>,
]

function renderMessageInner(
  taskNumber: number | string,
  m: Msg,
  onSendDraft: (draftId: string, snapshot?: DraftSendSnapshot) => Promise<void>,
  onDiscardDraft: ((draftId: string) => Promise<void>) | undefined,
  onConfirmAction: (actionId: string) => Promise<void>,
  onDismissAction: ((actionId: string) => Promise<void>) | undefined,
  currentUser: Person,
  onToggleReaction?: (messageId: string, emoji: string) => void,
  onSetFeedback?: (messageId: string, verdict: 'up' | 'down') => void,
  onEditMessage?: (messageId: string, text: string) => Promise<void>,
): React.ReactNode {
  switch (m.kind) {
    // Live-progress status notes render exactly like Neo messages (they're
    // Neo-authored), but carry a distinct kind so the server's "did Neo
    // actually answer?" checks can ignore them.
    case 'progress':
    case 'message': {
      const body = withoutRecordingFrames(m.body ?? '')
      if (body === null) return null      // the message was only frames
      // A fired reminder — Neo's own clock going off, not anyone's message.
      // It renders as its own chip so the thread reads as Neo being reminded
      // and then answering. The stored body carries a
      // "⏰ **Reminder:**" prefix for the surfaces with no chip (Slack, the
      // brain's own transcript); strip it here, the chip is the label.
      if (m.is_reminder) {
        const spoken = stripReminderPrefix(body)
        return (
          <ReminderMessage
            time={fmtMsgTime(m.created_at)}
            speakText={spoken}
            label={isEditWake(body) ? `${assistantName()} noticed an edit` : undefined}
          >
            <Markdown text={spoken} />
          </ReminderMessage>
        )
      }
      const reactProps = onToggleReaction
        ? {
            messageId: String(m.id),
            reactions: m.reactions,
            onToggleReaction: (emoji: string) => onToggleReaction(String(m.id), emoji),
          }
        : {}
      if (isOwnerMsg(m)) {
        // EDIT: the viewer's own saved message (numeric id) —
        // the server re-checks authorship on the PATCH.
        const editable = onEditMessage && typeof m.id === 'number' && !m.author_task
        return (
          <UserMessage
            person={currentUser}
            time={fmtMsgTime(m.created_at)}
            source={sourceLabel(m.source)}
            attachments={m.attachments}
            editText={editable ? (m.body ?? '') : undefined}
            onEdit={editable ? (text: string) => onEditMessage!(String(m.id), text) : undefined}
            editedAt={m.edited_at}
            edits={m.edits}
            {...reactProps}
          >
            <Markdown text={body} />
          </UserMessage>
        )
      }
      // A non-owner human participant (e.g. Jordan replying in Slack) — render
      // a left-aligned bubble with THEIR OWN avatar + name, so it's clearly
      // them (not the owner on the right, and NOT Neo — a Neo avatar here was
      // wrong). Carries their attachments (e.g. an image they shared).
      if (m.is_participant) {
        // Another task's agent posting here (author "task:<n>"): the name is
        // "Task <n> — <its title>" and links back to that task's thread.
        const agentTask = m.author_task ?? null
        const p = personFromName(m.author_name || (agentTask ? `Task ${agentTask}` : 'Teammate'))
        return (
          <ParticipantMessage
            person={p}
            time={fmtMsgTime(m.created_at)}
            source={sourceLabel(m.source)}
            attachments={m.attachments}
            nameLink={agentTask ? `/tasks/${agentTask}` : undefined}
            {...reactProps}
          >
            <Markdown text={body} />
          </ParticipantMessage>
        )
      }
      // Tool-call summary ("(5 tool calls — Bash, Read)") → compact pill with
      // per-tool icons that expands to list the tools, instead of italic text.
      const toolSum = parseToolSummary(body)
      if (toolSum) {
        return <ToolSummary count={toolSum.count} tools={toolSum.tools} />
      }
      // Neo (or any non-user participant). If a non-Neo source had a name
      // we'd render a ParticipantMessage; the single-participant surface only
      // has the user + Neo, so default to Neo.
      if (m.source && m.source.toLowerCase() !== 'echo' && m.source.toLowerCase() !== 'vulcan') {
        // A participant message from another person/surface — show their name.
        const p = personFromName(m.source)
        return (
          <NeoMessage time={fmtMsgTime(m.created_at)} source={sourceLabel(m.source)} {...reactProps}>
            <span className="mb-0.5 block text-2xs font-medium text-ink-muted">
              <ContactChip label={p.name}>
                <span>{p.name}</span>
              </ContactChip>
            </span>
            <Markdown text={body} />
          </NeoMessage>
        )
      }
      return (
        <NeoMessage
          time={fmtMsgTime(m.created_at)}
          source={sourceLabel(m.source)}
          speakText={body}
          speakId={String(m.id)}
          {...reactProps}
          feedback={m.feedback}
          onFeedback={
            onSetFeedback
              ? (verdict: 'up' | 'down') => onSetFeedback(String(m.id), verdict)
              : undefined
          }
        >
          <Markdown text={body} />
          {taskRefsIn(body, Number(taskNumber)).map(n => (
            <TaskRefCard key={n} taskNumber={n} />
          ))}
          {m.tools && m.tools.length > 0 && <ToolsUsed tools={m.tools} className="mt-1.5" />}
        </NeoMessage>
      )
    }
    case 'draft': {
      // Every card kind wraps in Pinnable: the hover pin keeps it in the
      // right-side dock (PinDock). The wrapper is a no-op without a card id.
      const card = (() => {
        // Remote-browser stream/replay rides the draft plumbing (type:'browser')
        // so it needs no new storage kind — but renders as a player, not a draft.
        if (m.draft_meta?.type === 'browser') {
          return <BrowserRunCard taskNumber={taskNumber} meta={m.draft_meta} />
        }
        // A hub card for ANOTHER thread: its live last message, its still-open
        // cards (acted on in place, in that thread), and a reply box.
        // A Neo app, as a card: resume it, and see which version is live.
        if (m.draft_meta?.type === 'app') {
          return <AppCard meta={m.draft_meta} />
        }
        // A vault authenticator code, live in the thread (pinnable like any card).
        if (m.draft_meta?.type === 'otp') {
          return <OtpCard meta={m.draft_meta} />
        }
        // A pane_pilot sign-in wall: one tap opens that live tab.
        if (m.draft_meta?.type === 'pane') {
          return <PaneWallCard meta={m.draft_meta} taskNumber={taskNumber} />
        }
        if (m.draft_meta?.type === 'thread') {
          return (
            <ThreadCard
              meta={m.draft_meta as unknown as Record<string, unknown>}
              hubTaskNumber={taskNumber}
            />
          )
        }
        return (
          <DraftCardContainer
            taskNumber={taskNumber}
            rowId={typeof m.id === 'number' ? m.id : undefined}
            draftId={m.draft_id}
            meta={m.draft_meta}
            onSend={snapshot => onSendDraft(String(m.draft_id), snapshot)}
            onDiscard={onDiscardDraft ? () => onDiscardDraft(String(m.draft_id)) : undefined}
          />
        )
      })()
      const t = String(m.draft_meta?.type ?? '').toLowerCase()
      return (
        <Pinnable taskNumber={taskNumber} cardId={m.draft_id} dockable={t === 'browser'}>
          <VoiceCardRoot id={m.draft_id} taskNumber={taskNumber} screen={t === 'browser' || t === 'cart'}>
            {card}
          </VoiceCardRoot>
        </Pinnable>
      )
    }
    case 'action_confirm':
      return (
        <Pinnable taskNumber={taskNumber} cardId={m.action_id ? String(m.action_id) : null}>
          <VoiceCardRoot id={m.action_id ? String(m.action_id) : null} taskNumber={taskNumber}>
          <ActionConfirmCard
            taskNumber={taskNumber}
            actionId={String(m.action_id)}
            body={m.body}
            confirmed={m.confirmed}
            dismissed={Boolean((m.draft_meta as { dismissed?: boolean } | undefined)?.dismissed)}
            onConfirm={() => onConfirmAction(String(m.action_id))}
            onDismiss={onDismissAction ? () => onDismissAction(String(m.action_id)) : undefined}
          />
          </VoiceCardRoot>
        </Pinnable>
      )
    case 'call': {
      // A voice call that ended. Its turns are ordinary messages above this
      // row — this is just the rule under them.
      const meta = (m.draft_meta ?? {}) as {
        duration_secs?: number
        turns?: number
        reply_ms_median?: number | null
      }
      return (
        <CallSummary
          durationSecs={meta.duration_secs}
          turns={meta.turns}
          replyMsMedian={meta.reply_ms_median}
        />
      )
    }
    case 'connect':
      return (
        <Pinnable taskNumber={taskNumber} cardId={m.draft_id} dockable>
          <VoiceCardRoot id={m.draft_id} taskNumber={taskNumber} screen>
            <ConnectCard meta={m.draft_meta} />
          </VoiceCardRoot>
        </Pinnable>
      )
    case 'secret':
      return (
        <Pinnable taskNumber={taskNumber} cardId={m.draft_id}>
          <VoiceCardRoot id={m.draft_id} taskNumber={taskNumber} screen>
            <SecretCard
              taskNumber={taskNumber}
              meta={m.draft_meta as unknown as SecretMeta}
              confirmed={m.confirmed}
            />
          </VoiceCardRoot>
        </Pinnable>
      )
    default:
      return null
  }
}

/** Marks a card root for hands-free voice (lib/cardControls): the card is
 *  findable by its draft / action id, and voice reads + presses what is
 *  actually inside it. ONE place, so every card — including ones not written
 *  yet — is voice-operable without voice code. `screen` = only finishable on
 *  screen (connect, secret, browser, cart): voice says "open task N". The
 *  wrapper sits INSIDE Pinnable so the pin toggle is not a spoken option. */
export function VoiceCardRoot({
  id,
  taskNumber,
  screen,
  children,
}: {
  id?: string | null
  taskNumber: number | string
  screen?: boolean
  children: React.ReactNode
}) {
  const v = (id || '').trim()
  if (!v) return <>{children}</>
  return (
    <div
      data-voice-card={v}
      data-voice-task={String(taskNumber)}
      {...(screen ? { 'data-voice-screen': '' } : {})}
    >
      {children}
    </div>
  )
}

function toolSummary(tc: Msg): string {
  if (tc.tool_args && typeof tc.tool_args === 'object') {
    const entries = Object.entries(tc.tool_args as Record<string, unknown>)
    if (entries.length > 0) {
      return entries
        .slice(0, 2)
        .map(([k, v]) => `${k}: ${truncate(String(v), 40)}`)
        .join(', ')
    }
  }
  if (typeof tc.tool_args === 'string' && tc.tool_args) return truncate(tc.tool_args, 60)
  if (tc.tool_output) return truncate(tc.tool_output.split('\n')[0], 60)
  return 'ran'
}

function toolDetail(tc: Msg): string | undefined {
  const parts: string[] = []
  if (tc.tool_args != null) {
    const args = typeof tc.tool_args === 'string' ? tc.tool_args : safeJson(tc.tool_args)
    if (args) parts.push(`args:\n${args}`)
  }
  if (tc.tool_output) parts.push(`output:\n${tc.tool_output}`)
  return parts.length > 0 ? parts.join('\n\n') : undefined
}

function truncate(s: string, n: number): string {
  return s.length > n ? s.slice(0, n - 1) + '…' : s
}

function safeJson(v: unknown): string {
  try {
    return JSON.stringify(v, null, 2)
  } catch {
    return String(v)
  }
}
