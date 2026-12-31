import { useKeepOnScreen } from '../../lib/visibleArea'
import { useCallback, useEffect, useRef, useState } from 'react'
import { CardFooter } from './CardChrome'
import { createPortal } from 'react-dom'
import {
  PaperPlaneTilt,
  CheckCircle,
  CircleNotch,
  WarningCircle,
  Trash,
  Paperclip,
  Plus,
  X,
  ArrowBendUpLeft,
  ArrowBendDoubleUpLeft,
  ArrowBendUpRight,
  CaretDown,
  Sparkle,
} from '@phosphor-icons/react'
import clsx from 'clsx'
import { AccentButton, StatePill } from '../ui'
import { Avatar } from '../Avatar'
import { ContactChip } from '../ContactPopover'
import { SELF } from '../../lib/people'
import {
  DRAFT_STATUS_POLL_MS,
  draftStatusHiddenPollMs,
} from '../../lib/draftStatusPoll'
import { personFromName } from '../../lib/live'
import { ContactPillInput } from '../ContactPillInput'
import { EmailBodyEditor, LinkMenu } from './EmailBodyEditor'
import { sanitizeEmailHtml, emailHtmlToText } from '../../lib/emailHtml'
import { RichBodyEditor } from './RichBodyEditor'
import { ScheduleControl } from './ScheduleControl'
import { asShown, useServedChange } from '../../lib/shownCard'
import { EmailThreadTrail, ThreadSince } from './EmailThreadTrail'
import type { ThreadMessage } from '../../lib/api'
import { mailDomain, mailPeople } from '../../lib/mailAddress'
import { startPoll } from '../../lib/poll'
import {
  updateDraft,
  replyFromCard,
  getDraftStatus,
  getDraftAttachments,
  addDraftAttachment,
  deleteDraftAttachment,
  draftAttachmentPreviewUrl,
  type DraftMeta,
  type DraftSendSnapshot,
  type CanonicalDraft,
  type DraftPatch,
  type DraftAttachment,
  getMe,
  type Me,
} from '../../lib/api'

/**
 * The signed-in identity, fetched once per page load and shared by every card.
 * `SELF` in lib/people is a MOCK constant pinned to the app's first user, so
 * anything rendered from it names that user no matter who is actually signed
 * in. Cards say who an email goes out as, so they resolve the real session
 * instead and keep SELF only as the pre-resolution fallback.
 */
let mePromise: Promise<Me> | null = null
function loadMe(): Promise<Me> {
  if (!mePromise) mePromise = getMe().catch(err => { mePromise = null; throw err })
  return mePromise
}

/**
 * Inline-editable email draft artifact (B2). Mirrors the mock's
 * `EmailArtifact` + entity-pill look, but writes changes back to the server
 * via `PATCH /api/tasks/{n}/drafts/{id}`.
 *
 * Behaviour:
 *  - to / cc render as removable recipient chips; an inline input adds more.
 *  - subject is an input, body a textarea.
 *  - edits commit on blur and on a short debounce; on commit we PATCH only the
 *    changed fields and reconcile against the server's canonical draft.
 *  - a subtle saving / saved / error indicator reflects write-back state;
 *    on failure we revert to the last server-confirmed value and show a message.
 *  - Send flushes any pending edit first, then calls `onSend` (the B1 send
 *    endpoint), so what gets sent is always the current edited draft.
 *
 * This component is only mounted when the draft is editable (has a draft_id and
 * email-shaped metadata). Otherwise the caller falls back to the read-only B1
 * card.
 */

const DEBOUNCE_MS = 700

/** A recipient as the form models it: the address the mail goes to, or, when
 *  it cannot be read as exactly one, the entry as written (`unclear`). The
 *  server reads the field the same way (lib/mailAddress.ts). */
type Recipient = { value: string; unclear: boolean }

function toRecipients(value: unknown): Recipient[] {
  return mailPeople(value).map(p => ({ value: p.address ?? p.raw, unclear: !p.address }))
}

type SendAs = 'echo' | 'user'

type FormState = {
  to: Recipient[]
  cc: Recipient[]
  bcc: Recipient[]
  subject: string
  body: string
  // The RICH body (sanitized HTML) being shown and edited in place;
  // '' = the plain editor. While rich, `body` is the server's plain mirror of
  // it (derived server-side on save) and is never edited directly.
  bodyHtml: string
  // Who the mail goes out AS. Default 'user' (from you) — safest, and what a
  // person expects for a reply; 'echo' sends from the shared echo@ mailbox.
  sendAs: SendAs
}

const asSendAs = (v: unknown): SendAs => (v === 'echo' ? 'echo' : 'user')

/** Human-readable file size for an attachment chip. */
function fmtBytes(bytes: number): string {
  if (!bytes) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

/** The card is a plain-text editor; a body that arrived as HTML (<br>, <p>)
 *  from the brain would show literal tags. Convert breaks to newlines and strip
 *  tags for display + editing. */
export function bodyToText(v: unknown): string {
  if (typeof v !== 'string') return ''
  if (!/[<&]/.test(v)) return v // fast path: already plain (markdown links kept)
  let s = v
    // Preserve hyperlinks: <a href="U">T</a> -> [T](U) markdown, so the URL
    // survives the plain-text editor (bare tag-strip lost it → dead link text).
    .replace(/<a\b[^>]*\bhref=["']([^"']+)["'][^>]*>(.*?)<\/a>/gis, '[$2]($1)')
    .replace(/<\s*br\s*\/?>/gi, '\n')
    .replace(/<\s*\/\s*p\s*>/gi, '\n\n')
    .replace(/<\s*p[^>]*>/gi, '')
    // Outlook composes DIV-per-line (blank line = <div><br></div>). Silently
    // stripping the divs joined paragraphs with a single \n — the status
    // poll's mirror then squished the draft's paragraph gaps, which is what
    // "editing strips the double newlines" actually was.
    .replace(/<\s*\/\s*div\s*>/gi, '\n')
    .replace(/<\s*div[^>]*>/gi, '')
    .replace(/<[^>]+>/g, '')
  const ta = typeof document !== 'undefined' ? document.createElement('textarea') : null
  if (ta) { ta.innerHTML = s; s = ta.value }
  return s.replace(/\n{3,}/g, '\n\n').trim()
}

function metaToForm(meta: DraftMeta | undefined): FormState {
  return {
    to: toRecipients(meta?.to),
    cc: toRecipients(meta?.cc),
    bcc: toRecipients(meta?.bcc),
    subject: typeof meta?.subject === 'string' ? meta.subject : '',
    body: bodyToText(meta?.body),
    bodyHtml: sanitizeEmailHtml(meta?.body_html),
    sendAs: asSendAs(meta?.send_as),
  }
}

function canonicalToForm(d: CanonicalDraft): FormState {
  // Reuse the same tolerant coercion as the initial parse: the server has
  // returned a scalar `to` string (not an array) for provider-created drafts,
  // and `.map` on a string throws — which surfaced as a bogus "save error"
  // that blocked Send. Never trust the field to already be an array.
  return {
    to: toRecipients(d.to),
    cc: toRecipients(d.cc),
    bcc: toRecipients(d.bcc),
    subject: d.subject ?? '',
    body: bodyToText(d.body),
    bodyHtml: sanitizeEmailHtml(d.body_html),
    sendAs: asSendAs(d.send_as),
  }
}

function sameList(a: Recipient[], b: Recipient[]): boolean {
  if (a.length !== b.length) return false
  return a.every((r, i) => r.value === b[i].value)
}

type SaveState = { kind: 'idle' } | { kind: 'saving' } | { kind: 'saved' } | { kind: 'error'; message: string }

export function EditableEmailDraftCard({
  taskNumber,
  draftId,
  meta,
  onSend,
  onDiscard,
}: {
  taskNumber: number | string
  draftId: string
  meta: DraftMeta | undefined
  onSend: (snapshot?: DraftSendSnapshot) => Promise<void>
  /** Discard the draft (delete the card + backing mailbox draft). */
  onDiscard?: () => Promise<void>
}) {
  // `form` is the live, user-facing state. `serverRef` tracks the last
  // server-confirmed state so we can compute minimal patches and revert on
  // failure.
  const [form, setForm] = useState<FormState>(() => metaToForm(meta))
  const serverRef = useRef<FormState>(form)
  // RICH BODY. The server projects `body_html` only when Send
  // would transmit it (the plain body still matches the one it was emitted
  // with), so showing it here IS what goes out. It is edited IN PLACE
  // (form.bodyHtml, autosaved as `body_html` like the plain body); "Edit as
  // plain text" switches to the plain editor and retires it server-side.
  //
  // Bumped whenever a rich save starts/lands: a status poll that was in flight
  // across a save reports the provider draft from BEFORE it, so its body must
  // not be read as "edited in Outlook" (it would retire the human's rich edit).
  const richGenRef = useRef(0)
  // The first external body the status poll reports while rich: the provider
  // draft's own text rendering of the HTML. A LATER, different one means the
  // person edited the draft in Outlook — then their edit wins and the card
  // falls back to the plain mirror (today's behaviour).
  const extBodyRef = useRef<string | null>(null)
  // Links in the RICH body keep the same chip menu as the editor (Open / Copy)
  // instead of navigating away on tap — an earlier version rendered them as bare
  // target=_blank anchors with no popup.
  const [richLinkMenu, setRichLinkMenu] =
    useState<{ url: string; at: { top: number; left: number } } | null>(null)
  const onRichLinkClick = useCallback((a: HTMLAnchorElement) => {
    const r = a.getBoundingClientRect()
    setRichLinkMenu({
      url: a.getAttribute('href') ?? '',
      at: { top: r.bottom + 6, left: Math.max(8, Math.min(r.left, window.innerWidth - 248)) },
    })
  }, [])
  // Who is actually signed in (see loadMe above). Until it resolves we fall
  // back to the mock SELF, which is right for the first user and wrong for
  // everyone else -- so never let it be the thing a send is confirmed against
  // once the real value is available.
  const [me, setMe] = useState<Me | null>(null)
  useEffect(() => {
    let live = true
    loadMe().then(m => { if (live) setMe(m) }).catch(() => {})
    return () => { live = false }
  }, [])
  const selfEmail = (me?.email || '').trim() || SELF.email
  const selfName = (me?.name || '').trim() || me?.email?.trim() || SELF.name
  // The assistant's own identity comes from org config (/api/me → org); an
  // instance that hasn't configured a mailbox shows the name alone.
  const asstName = (me?.org?.assistant_name || '').trim() || 'Neo'
  const asstMailbox = (me?.org?.assistant_mailbox || '').trim().toLowerCase()
  const asstIdentity = asstMailbox ? `${asstName} <${asstMailbox}>` : asstName
  // Always-current mirror of `form`, so an async save can tell whether the user
  // has typed MORE since the request went out (if so, never clobber the live
  // input — that's the cursor-jumps-to-end bug).
  const formRef = useRef<FormState>(form)
  useEffect(() => {
    formRef.current = form
  }, [form])
  const [saveState, setSaveState] = useState<SaveState>({ kind: 'idle' })
  // (Cc/Bcc rows are now always rendered while editing — chips drag between
  // lines, and a hidden row can't be a drop target — so the old show/hide
  // toggles are gone.)

  const [sending, setSending] = useState(false)
  // Seed from the server-persisted flag so a sent draft still reads as "Sent"
  // when the task is re-opened (the send path writes meta.sent=true). Without
  // this the card reset to live Send/Discard buttons on remount.
  const [sent, setSent] = useState<boolean>(() =>
    Boolean((meta as { sent?: boolean } | undefined)?.sent),
  )
  // The useState initializer only runs ONCE. On navigate-back the page mounts
  // this card from a STALE cache (no sent flag), then the fresh server load
  // arrives with meta.sent=true — so sync it here or the card would wrongly
  // show Send/Discard again after a real send (persistence).
  useEffect(() => {
    if ((meta as { sent?: boolean } | undefined)?.sent) setSent(true)
  }, [meta])
  // Pending scheduled send (epoch secs) — hydrated from the /status poll so
  // the "Scheduled · …" pill survives reload/remount; updated locally the
  // moment the user schedules/cancels. schedLocalRef guards against a stale
  // in-flight poll response briefly reverting a just-made local change.
  const [schedAt, setSchedAt] = useState<number | null>(null)
  const schedLocalRef = useRef(0)
  // Attachments on the backing Outlook draft (view/add/remove), kept in sync
  // with the real draft via the poll below + the initial load.
  const [attachments, setAttachments] = useState<DraftAttachment[]>([])
  const [attBusy, setAttBusy] = useState(false)
  const [attError, setAttError] = useState<string | null>(null)
  // Server answered the last poll from memory because Microsoft Graph is
  // failing (Exchange outage). Shown as a muted line, nothing else
  // changes: the card keeps the last state it knew.
  const [graphDegraded, setGraphDegraded] = useState(false)
  const fileInputRef = useRef<HTMLInputElement>(null)
  // Real-time send sync: while the draft is still open + unsent, poll ~5s so
  // the card flips to "Sent" if it was sent from an external mail client
  // (Superhuman/Outlook) — the backend detects the draft left Drafts / a
  // matching message is in Sent — and mirrors external attachment/body edits.
  //
  // Through startPoll: one poll in flight, each aborted at
  // 10 s, backoff after failures, and a page-wide cap. The interval used to
  // fire regardless of whether the previous poll had returned, so when
  // /status hung on a failing Graph (20-80 s per call) one card stacked six
  // hung requests — every connection Safari has on HTTP/1.1 — and the
  // message box reported "Send timed out" against a server answering in
  // 20 ms.
  // Read at every reschedule: a pending scheduled send keeps the hidden-tab
  // cadence fast (see draftStatusPoll).
  const schedAtRef = useRef<number | null>(schedAt)
  useEffect(() => { schedAtRef.current = schedAt }, [schedAt])
  useEffect(() => {
    if (sent || sending || !draftId) return
    const h = startPoll(signal => {
      const gen = richGenRef.current
      return getDraftStatus(taskNumber, draftId, signal)
        .then(r => {
          if (!mountedRef.current) return
          setGraphDegraded(Boolean(r.degraded))
          if (r.sent) setSent(true)
          // Hydrate/sync the pending schedule so the "Scheduled · …" pill
          // survives reload/remount (the backend keeps the real state). Skip
          // for 10s after a local schedule/cancel so an in-flight stale poll
          // can't briefly revert the pill.
          if (r.scheduled_at !== undefined && Date.now() - schedLocalRef.current > 10_000) {
            setSchedAt(r.scheduled_at ?? null)
          }
          // Live-sync attachments added/removed in Superhuman/Outlook.
          if (r.attachments) setAttachments(r.attachments)
          // Live-sync external body/recipient/subject edits — but ONLY when the
          // user has no local unsaved edits (form == server baseline), so we
          // never clobber active typing (the cursor-jump hazard).
          if (r.draft) {
            const cur = formRef.current
            const base = serverRef.current
            // An unsaved rich edit (bodyHtml ahead of the server) is active
            // typing too — never let the poll replace it.
            const clean =
              cur.subject === base.subject && cur.body === base.body &&
              cur.bodyHtml === base.bodyHtml &&
              sameList(cur.to, base.to) && sameList(cur.cc, base.cc)
            if (clean) {
              let extBody = bodyToText(r.draft.body)
              let extHtml = cur.bodyHtml
              if (cur.bodyHtml) {
                // While the card shows the rich body, the provider's flattened
                // text of it is not an edit — keep ours, unless the external
                // text CHANGED since we first saw it (edited in Outlook). A
                // poll that straddled our own rich save proves nothing.
                if (gen !== richGenRef.current) {
                  extBody = cur.body
                } else {
                  if (extBodyRef.current === null) extBodyRef.current = extBody
                  if (extBody === extBodyRef.current) extBody = cur.body
                  else extHtml = ''
                }
              }
              const ext: FormState = {
                ...cur,
                subject: r.draft.subject,
                to: toRecipients(r.draft.to),
                cc: toRecipients(r.draft.cc),
                body: extBody,
                bodyHtml: extHtml,
              }
              const changed =
                ext.subject !== cur.subject || ext.body !== cur.body ||
                ext.bodyHtml !== cur.bodyHtml ||
                !sameList(ext.to, cur.to) || !sameList(ext.cc, cur.cc)
              if (changed) {
                serverRef.current = ext
                setForm(ext)
              }
            }
          }
        })
    },
      // Immediate first check (schedule pill + Sent flag hydrate on open,
      // not 5 s later), then keep polling: 5 s on screen, 15 s while the tab
      // is hidden, straight back to 5 s when it shows.
      {
        intervalMs: DRAFT_STATUS_POLL_MS,
        hiddenIntervalMs: () => draftStatusHiddenPollMs(schedAtRef.current),
      },
    )
    return h.stop
  }, [sent, sending, draftId, taskNumber])
  // A card sent before sent cards kept their rich body shows tables and
  // numbered lists flattened. The poll above is off once sent, so ask ONCE:
  // the server backfills the sent message's own HTML (pinned to its text).
  const sentRichAskedRef = useRef(false)
  useEffect(() => {
    if (!sent || sending || !draftId || form.bodyHtml || sentRichAskedRef.current) return
    sentRichAskedRef.current = true
    // Not aborted on cleanup: the ref makes it one-shot, and StrictMode's
    // double-run would otherwise abort the only request. mountedRef guards.
    getDraftStatus(taskNumber, draftId)
      .then(r => {
        if (!mountedRef.current) return
        if (r.attachments) setAttachments(r.attachments)
        const html = sanitizeEmailHtml(r.draft?.body_html)
        if (!r.draft || !html) return
        const ext: FormState = {
          ...formRef.current,
          body: bodyToText(r.draft.body),
          bodyHtml: html,
        }
        serverRef.current = ext
        setForm(ext)
      })
      .catch(() => {})
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sent, sending, draftId, taskNumber])
  // Initial attachment load (runs regardless of sent, so a sent draft still
  // shows what went out).
  useEffect(() => {
    if (!draftId) return
    const ctrl = new AbortController()
    getDraftAttachments(taskNumber, draftId, ctrl.signal)
      .then(r => {
        if (mountedRef.current) setAttachments(r.attachments || [])
      })
      .catch(() => {})
    return () => ctrl.abort()
  }, [draftId, taskNumber])
  const [sendError, setSendError] = useState<string | null>(null)
  const [discarding, setDiscarding] = useState(false)
  const [discarded, setDiscarded] = useState(false)

  const debounceRef = useRef<number | undefined>(undefined)
  const savedTimerRef = useRef<number | undefined>(undefined)
  // Monotonic id so an older in-flight save can't clobber a newer one.
  const saveSeqRef = useRef(0)
  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      if (debounceRef.current) window.clearTimeout(debounceRef.current)
      if (savedTimerRef.current) window.clearTimeout(savedTimerRef.current)
    }
  }, [])

  /** Build a patch of only the fields that diverge from the server copy. */
  const diffPatch = useCallback((next: FormState): DraftPatch => {
    const base = serverRef.current
    const patch: DraftPatch = {}
    if (!sameList(next.to, base.to)) patch.to = next.to.map(r => r.value)
    if (!sameList(next.cc, base.cc)) patch.cc = next.cc.map(r => r.value)
    if (!sameList(next.bcc, base.bcc)) patch.bcc = next.bcc.map(r => r.value)
    if (next.subject !== base.subject) patch.subject = next.subject
    if (next.body !== base.body) patch.body = next.body
    // Rich edit → body_html (the server derives the plain body from it);
    // '' after rich = the switch to plain text.
    if (next.bodyHtml !== base.bodyHtml) patch.body_html = next.bodyHtml
    if (next.sendAs !== base.sendAs) patch.send_as = next.sendAs
    return patch
  }, [])

  /** Commit the current form to the server. Resolves to true on success. */
  const commit = useCallback(
    async (next: FormState): Promise<boolean> => {
      const patch = diffPatch(next)
      if (Object.keys(patch).length === 0) return true
      const seq = ++saveSeqRef.current
      const richSave = patch.body_html !== undefined
      if (richSave) richGenRef.current++
      setSaveState({ kind: 'saving' })
      try {
        const res = await updateDraft(taskNumber, draftId, patch)
        if (richSave) {
          // The provider draft now holds the edited HTML: re-baseline the
          // "edited in Outlook" detector on the next poll.
          richGenRef.current++
          extBodyRef.current = null
        }
        if (!mountedRef.current || seq !== saveSeqRef.current) return true
        // Reconcile against the server's canonical copy. Update the diff
        // baseline ALWAYS, but only re-apply to the live form when the user
        // hasn't typed since we sent this request. Re-applying mid-typing
        // replaced the textarea value and snapped the cursor to the end,
        // mangling a half-typed reply — the reported text-box bug.
        const confirmed = canonicalToForm(res.draft)
        serverRef.current = confirmed
        const cur = formRef.current
        const untouchedSinceSend =
          cur.subject === next.subject &&
          cur.body === next.body &&
          cur.bodyHtml === next.bodyHtml &&
          cur.sendAs === next.sendAs &&
          sameList(cur.to, next.to) &&
          sameList(cur.cc, next.cc) &&
          sameList(cur.bcc, next.bcc)
        if (untouchedSinceSend) setForm(confirmed)
        setSaveState({ kind: 'saved' })
        if (savedTimerRef.current) window.clearTimeout(savedTimerRef.current)
        savedTimerRef.current = window.setTimeout(() => {
          if (mountedRef.current) setSaveState({ kind: 'idle' })
        }, 1600)
        return true
      } catch (e) {
        if (!mountedRef.current || seq !== saveSeqRef.current) return false
        // Revert to the last server-confirmed state and surface the error.
        setForm(serverRef.current)
        setSaveState({
          kind: 'error',
          message: e instanceof Error ? e.message : 'Could not save changes',
        })
        return false
      }
    },
    [diffPatch, draftId, taskNumber],
  )

  /** Schedule a debounced commit (used for free-typing in subject/body). */
  const scheduleCommit = useCallback(
    (next: FormState) => {
      if (debounceRef.current) window.clearTimeout(debounceRef.current)
      debounceRef.current = window.setTimeout(() => {
        void commit(next)
      }, DEBOUNCE_MS)
    },
    [commit],
  )

  /** Commit immediately, cancelling any pending debounce (blur / structural
   *  edits like add/remove recipient). */
  const flushCommit = useCallback(
    (next: FormState) => {
      if (debounceRef.current) window.clearTimeout(debounceRef.current)
      void commit(next)
    },
    [commit],
  )

  const updateField = useCallback(
    (patch: Partial<FormState>, opts?: { immediate?: boolean }) => {
      setForm(prev => {
        const next = { ...prev, ...patch }
        if (opts?.immediate) flushCommit(next)
        else scheduleCommit(next)
        return next
      })
    },
    [flushCommit, scheduleCommit],
  )

  // Structural address edits (add/remove pill) commit immediately. The
  // ContactPillInput owns dedupe/validation and hands us the full next list of
  // address strings; we map back to Recipient[] at the boundary.
  const setAddresses = useCallback(
    (field: 'to' | 'cc' | 'bcc', addrs: string[]) => {
      updateField({ [field]: toRecipients(addrs) } as Partial<FormState>, {
        immediate: true,
      })
    },
    [updateField],
  )

  // Drag a chip between To/Cc/Bcc: remove from the source list + add to the
  // target in ONE form update (atomic — a two-step would race the PATCH).
  const moveAddress = useCallback(
    (addr: string, from: string, to: 'to' | 'cc' | 'bcc') => {
      const F = ['to', 'cc', 'bcc'] as const
      if (!F.includes(from as (typeof F)[number]) || from === to) return
      const src = from as 'to' | 'cc' | 'bcc'
      const cur = formRef.current
      const low = addr.toLowerCase()
      const nextSrc = cur[src].filter(r => r.value.toLowerCase() !== low)
      const nextDst = cur[to].some(r => r.value.toLowerCase() === low)
        ? cur[to]
        : [...cur[to], ...toRecipients([addr])]
      updateField({ [src]: nextSrc, [to]: nextDst } as Partial<FormState>, {
        immediate: true,
      })
    },
    [updateField],
  )

  // The served card changed (a reload after a turn rewrote it): display it,
  // unless the person has edits here that are not saved yet.
  useServedChange(JSON.stringify(metaToForm(meta)), () => {
    if (debounceRef.current && Object.keys(diffPatch(formRef.current)).length) return
    const next = metaToForm(meta)
    serverRef.current = next
    extBodyRef.current = null
    richGenRef.current++
    setForm(next)
  })

  /** Exactly what this card is displaying. The server re-applies the fields to
   *  the backing draft before transmitting and compares the rest, so a brain
   *  edit that landed after our last poll can never ride along unseen. */
  const displayed = useCallback((): DraftSendSnapshot => ({
    to: form.to.map(r => r.value),
    cc: form.cc.map(r => r.value),
    bcc: form.bcc.map(r => r.value),
    subject: form.subject,
    // Rich body on screen: send THAT (the server derives the plain body
    // from it), so what goes out is the HTML the person is looking at.
    ...(form.bodyHtml ? { body_html: form.bodyHtml } : { body: form.body }),
    shown: asShown(meta, {
      body_html: form.bodyHtml,
      ...(form.sendAs !== asSendAs(meta?.send_as) ? { send_as: form.sendAs } : {}),
    }),
  }), [form, meta])

  const handleSend = useCallback(async () => {
    setSendError(null)
    // HARD CONFIRM before anything leaves for an EXTERNAL recipient (outside our
    // corporate domains). This is the guard against an accidental one-tap send
    // to an outside party — it names exactly who + which identity it goes as.
    // The org's own mail domains (configured). Unconfigured → the sender's
    // own domain is the only internal one, so the confirm errs toward asking.
    const orgDomains = (me?.org?.internal_domains ?? []).map(d => d.toLowerCase())
    const selfDomain = selfEmail.split('@')[1]?.toLowerCase() ?? ''
    const CORP = new Set(orgDomains.length ? orgDomains : selfDomain ? [selfDomain] : [])
    const everyone = [...form.to, ...form.cc, ...form.bcc]
    const unclear = everyone.filter(r => r.unclear).map(r => r.value)
    if (unclear.length > 0) {
      setSendError(
        `It is not clear which address this is: ${unclear.join(', ')}. Remove it and add the plain address.`,
      )
      return
    }
    const external = everyone.map(r => r.value).filter(a => !CORP.has(mailDomain(a)))
    if (external.length > 0) {
      // WHO IT ACTUALLY GOES OUT AS. This has to mirror draft_send.py's routing
      // exactly, because this dialog is the last thing read before an
      // irreversible send. The server picks, in order:
      //   send_as='echo'                      -> the assistant's mailbox
      //   send_via google_* (and send_as!=echo) -> that connected Google account
      //   otherwise                           -> the signed-in user's mailbox
      // This used to print `you <SELF.email>` for everything except Neo, but
      // the confirm step must name the mailbox the draft really sends from,
      // including a connected Google account.
      const via = typeof meta?.send_via === 'string' ? meta.send_via.trim() : ''
      const viaGoogle = via.toLowerCase().startsWith('google')
      const viaFrom =
        viaGoogle && typeof meta?.from === 'string' && meta.from.trim()
          ? meta.from.trim()
          : ''
      const identity =
        form.sendAs === 'echo' ? asstIdentity
        : viaFrom ? `you <${viaFrom}>`
        // send_via named a Google connection but the card carries no address:
        // say which account it is rather than naming the wrong mailbox.
        : viaGoogle ? `you, from your connected Google account (${via})`
        : `you <${selfEmail}>`
      const ok = window.confirm(
        `Send this to EXTERNAL recipient(s)?\n\n${external.join('\n')}\n\n` +
          `It will go out as ${identity} and cannot be unsent.`,
      )
      if (!ok) return
    }
    // Flush any pending edit so the server has the latest before we send.
    if (debounceRef.current) window.clearTimeout(debounceRef.current)
    setSending(true)
    try {
      const ok = await commit(form)
      if (!ok) {
        setSending(false)
        setSendError('Resolve the save error above before sending.')
        return
      }
      await onSend(displayed())
      if (mountedRef.current) setSent(true)
    } catch (e) {
      if (mountedRef.current) setSendError(e instanceof Error ? e.message : 'Send failed')
    } finally {
      if (mountedRef.current) setSending(false)
    }
  }, [commit, displayed, form, meta, onSend, selfEmail, me, asstIdentity])

  // "Edit as plain text": retire the rich body (server keeps the plain one).
  // A rich edit not yet saved is carried into the plain text, never lost.
  const switchToPlain = useCallback(() => {
    if (debounceRef.current) window.clearTimeout(debounceRef.current)
    const cur = formRef.current
    const pending = cur.bodyHtml !== serverRef.current.bodyHtml
    updateField(
      { bodyHtml: '', ...(pending ? { body: emailHtmlToText(cur.bodyHtml) } : {}) },
      { immediate: true },
    )
  }, [updateField])

  const handleDiscard = useCallback(async () => {
    if (!onDiscard) return
    if (!window.confirm('Discard this draft? It will be deleted from your mailbox too.')) return
    setSendError(null)
    setDiscarding(true)
    try {
      await onDiscard()
      if (mountedRef.current) setDiscarded(true)
    } catch (e) {
      if (mountedRef.current) setSendError(e instanceof Error ? e.message : 'Discard failed')
    } finally {
      if (mountedRef.current) setDiscarding(false)
    }
  }, [onDiscard])

  const onAttachFile = useCallback(
    async (file: File) => {
      setAttError(null)
      setAttBusy(true)
      try {
        const r = await addDraftAttachment(taskNumber, draftId, file)
        if (mountedRef.current) setAttachments(r.attachments || [])
      } catch (e) {
        if (mountedRef.current)
          setAttError(e instanceof Error ? e.message : 'Could not attach the file')
      } finally {
        if (mountedRef.current) setAttBusy(false)
      }
    },
    [taskNumber, draftId],
  )

  // Conversation-lens tail: messages newer than this card's native message
  // (populated by the trail's single chain fetch). Hook lives ABOVE the
  // early returns.
  const [since, setSince] = useState<ThreadMessage[]>([])

  const onRemoveAttachment = useCallback(
    async (id: string) => {
      setAttError(null)
      setAttBusy(true)
      try {
        const r = await deleteDraftAttachment(taskNumber, draftId, id)
        if (mountedRef.current) setAttachments(r.attachments || [])
      } catch (e) {
        if (mountedRef.current)
          setAttError(e instanceof Error ? e.message : 'Could not remove the attachment')
      } finally {
        if (mountedRef.current) setAttBusy(false)
      }
    },
    [taskNumber, draftId],
  )

  if (discarded) {
    return (
      <div className="px-4 sm:px-8">
        <p className="ml-12 text-2xs text-ink-muted">🗑️ Draft discarded.</p>
      </div>
    )
  }

  // Deterministic card NATURE from the real sender — the label must never
  // lie (a received reply was captioned "Email draft" with a green "Sent"
  // pill, reading as if the owner sent it):
  //   received   → someone else's message, shown for reference
  //   sent       → our outbound message, actually sent
  //   draft      → our outbound message, not sent yet
  const _extFrom =
    typeof meta?.from === 'string' && meta.from ? meta.from.toLowerCase() : null
  // OUTBOUND wins over a stale from: a REPLY draft inherits
  // the counterparty's address in meta.from from the source message, so a mail
  // we sent read "Received". Anything we send FROM a connected account or AS
  // echo, or that already went out, is ours -- never received.
  const _isOutbound =
    !!meta?.send_via ||
    (typeof meta?.send_as === 'string' && meta.send_as.length > 0) ||
    sent
  const isReceived =
    !_isOutbound &&
    !!_extFrom &&
    _extFrom !== SELF.email.toLowerCase() &&
    _extFrom !== selfEmail.toLowerCase() &&
    !(asstMailbox && _extFrom === asstMailbox)
  const cardKind = isReceived ? 'received' : sent ? 'sent' : 'draft'
  // The address an unsent draft would go out from when sending as YOU. A card
  // built in a connected Google account (send_via) sends from THAT account, so
  // the picker must say so rather than the signed-in work mailbox.
  const draftFromAddress =
    !isReceived && _extFrom && !(asstMailbox && _extFrom === asstMailbox) ? _extFrom : selfEmail
  const kindLabel =
    cardKind === 'received' ? 'Email — received'
    : cardKind === 'sent' ? 'Email — sent'
    : 'Email draft'

  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label={kindLabel}
        className="ml-12 max-w-[40rem] overflow-hidden rounded-card border border-line bg-paper shadow-soft"
      >
        <header className="flex items-center justify-between border-b border-line px-4 py-2.5">
          <div className="flex items-center gap-2 text-2xs uppercase tracking-wide text-ink-muted">
            <span
              className={
                'inline-block h-1.5 w-1.5 rounded-pill ' +
                (cardKind === 'received' ? 'bg-blue' : cardKind === 'sent' ? 'bg-green' : 'bg-sand')
              }
            />
            {kindLabel}
          </div>
          <SaveIndicator state={saveState} />
        </header>

        {/* Collapsed conversation trail (Gmail-style): prior emails in this
            thread, above the reply. Renders nothing when there's no backing
            conversation. */}
        <EmailThreadTrail
          taskNumber={taskNumber}
          draftId={draftId}
          nativeId={
            typeof meta?.native_message_id === 'string'
              ? meta.native_message_id
              : undefined
          }
          onBelow={setSince}
        />

        <div className="divide-y divide-line px-4 text-[14px]">
          <Row label="From">
            {cardKind !== 'draft' && typeof meta?.from === 'string' && meta.from ? (
              // DETERMINISTIC sender: a card displaying an EXISTING message
              // (received, or already sent) carries the real from — render it
              // verbatim, never derive From from send_as (that showed "the owner"
              // on another sender's own email).
              //
              // cardKind gates this: an UNSENT draft also
              // carries a from when it was built in a connected Google account
              // (send_via), and printing that as static text silently removed
              // the only control for sending as Neo.
              // A draft is editable, so it gets the picker.
              <span className="text-ink-soft">
                {`${(meta.from_name as string) || meta.from} <${meta.from}>`}
              </span>
            ) : sent ? (
              <span className="text-ink-soft">
                {form.sendAs === 'echo'
                  ? asstIdentity
                  : `${selfName} <${selfEmail}>`}
              </span>
            ) : (
              <select
                value={form.sendAs}
                onChange={e =>
                  updateField({ sendAs: asSendAs(e.target.value) }, { immediate: true })
                }
                aria-label="Send as"
                className="rounded-pill border border-line bg-canvas px-2 py-0.5 text-[13px] text-ink-soft focus:outline-none focus-visible:ring-2 focus-visible:ring-sage"
              >
                {/* The "you" option must name the mailbox this draft actually
                    sends from — a draft in a connected Google account leaves
                    from THAT address, not the signed-in work mailbox. */}
                <option value="user">{`You — ${draftFromAddress}`}</option>
                <option value="echo">{asstMailbox ? `${asstName} — ${asstMailbox}` : asstName}</option>
              </select>
            )}
          </Row>

          {/* All three address lines render while editing (chips drag between
              them — a hidden Bcc can't be a drop target); a sent card shows
              only the lines that have recipients. */}
          <Row label="To">
            {sent ? (
              <StaticRecipients recipients={form.to} />
            ) : (
              <ContactPillInput
                showAddress
                value={form.to.map(r => r.value)}
                onChange={addrs => setAddresses('to', addrs)}
                placeholder="Add recipient"
                ariaLabel="Add recipient"
                field="to"
                onMoveIn={(addr, from) => moveAddress(addr, from, 'to')}
              />
            )}
          </Row>

          {(!sent || form.cc.length > 0) && (
            <Row label="Cc">
              {sent ? (
                <StaticRecipients recipients={form.cc} />
              ) : (
                <ContactPillInput
                  showAddress
                  value={form.cc.map(r => r.value)}
                  onChange={addrs => setAddresses('cc', addrs)}
                  placeholder="Add Cc recipient"
                  ariaLabel="Add Cc recipient"
                  field="cc"
                  onMoveIn={(addr, from) => moveAddress(addr, from, 'cc')}
                />
              )}
            </Row>
          )}

          {(!sent || form.bcc.length > 0) && (
            <Row label="Bcc">
              {sent ? (
                <StaticRecipients recipients={form.bcc} />
              ) : (
                <ContactPillInput
                  showAddress
                  value={form.bcc.map(r => r.value)}
                  onChange={addrs => setAddresses('bcc', addrs)}
                  placeholder="Add Bcc recipient"
                  ariaLabel="Add Bcc recipient"
                  field="bcc"
                  onMoveIn={(addr, from) => moveAddress(addr, from, 'bcc')}
                />
              )}
            </Row>
          )}

          <Row label="Subject">
            <input
              type="text"
              value={form.subject}
              disabled={sent}
              onChange={e => updateField({ subject: e.target.value })}
              onBlur={() => flushCommit(form)}
              spellCheck={false}
              placeholder="Subject"
              className="w-full bg-transparent text-ink placeholder:text-ink-muted focus:outline-none disabled:opacity-70"
            />
          </Row>
        </div>

        <div className="px-4 py-3">
          <label htmlFor={`email-body-${draftId}`} className="sr-only">
            Email body
          </label>
          {form.bodyHtml ? (
            <div>
              <RichBodyEditor
                id={`email-body-${draftId}`}
                html={form.bodyHtml}
                disabled={sent}
                // Emptied completely is still an edit (an empty body), not the
                // switch to plain text — which would bring the old text back.
                onHtml={(next, immediate) =>
                  updateField({ bodyHtml: next || '<p></p>' }, immediate ? { immediate: true } : undefined)
                }
                // A tap on a link (an Outlook @mention is a mailto: anchor) opens
                // the same Open / Copy menu as the plain editor.
                onLinkClick={onRichLinkClick}
              />
              {richLinkMenu && (
                <LinkMenu
                  url={richLinkMenu.url}
                  at={richLinkMenu.at}
                  onClose={() => setRichLinkMenu(null)}
                  onOpen={() => {
                    window.open(richLinkMenu.url, '_blank', 'noopener,noreferrer')
                    setRichLinkMenu(null)
                  }}
                  onCopy={() => {
                    navigator.clipboard?.writeText(richLinkMenu.url).catch(() => {})
                    setRichLinkMenu(null)
                  }}
                />
              )}
              {!sent && (
                <button
                  type="button"
                  onClick={switchToPlain}
                  className="mt-2 text-2xs text-ink-muted underline-offset-2 hover:text-ink hover:underline"
                  title="Editing switches this email to plain text; tables are sent as text"
                >
                  Edit as plain text
                </button>
              )}
            </div>
          ) : (
            <EmailBodyEditor
              id={`email-body-${draftId}`}
              value={form.body}
              disabled={sent}
              onBody={(next, immediate) =>
                updateField({ body: next }, immediate ? { immediate: true } : undefined)
              }
            />
          )}
        </div>

        {/* Attachments — mirrors the real Outlook draft (view/add/remove), so
            what's actually attached is visible without leaving Neo. */}
        {(attachments.length > 0 || !sent) && (
          <div className="border-t border-line px-4 py-2.5">
            <div className="flex flex-wrap items-center gap-1.5">
              {attachments.map(a => (
                <span
                  key={a.id}
                  className="group inline-flex max-w-[15rem] items-center gap-1.5 rounded-pill border border-line bg-canvas px-2 py-0.5 text-2xs text-ink-soft"
                >
                  <Paperclip size={12} weight="bold" className="shrink-0 text-ink-muted" />
                  <a
                    href={draftAttachmentPreviewUrl(taskNumber, draftId, a.id)}
                    target="_blank"
                    rel="noopener noreferrer"
                    title={`${a.name}${a.size ? ` · ${fmtBytes(a.size)}` : ''}`}
                    className="truncate hover:text-ink hover:underline"
                  >
                    {a.name}
                  </a>
                  {a.size ? <span className="shrink-0 text-ink-muted">{fmtBytes(a.size)}</span> : null}
                  {!sent && (
                    <button
                      type="button"
                      onClick={() => onRemoveAttachment(a.id)}
                      disabled={attBusy}
                      aria-label={`Remove ${a.name}`}
                      className="-mr-0.5 rounded-full p-0.5 text-ink-muted transition-colors hover:bg-bubble hover:text-red"
                    >
                      <X size={11} weight="bold" />
                    </button>
                  )}
                </span>
              ))}
              {!sent && (
                <>
                  <button
                    type="button"
                    onClick={() => fileInputRef.current?.click()}
                    disabled={attBusy}
                    className="inline-flex items-center gap-1 rounded-pill border border-line px-2 py-0.5 text-2xs font-medium text-ink-soft transition-colors hover:border-ink hover:text-ink disabled:opacity-60"
                  >
                    {attBusy ? (
                      <CircleNotch size={12} weight="bold" className="animate-spin" />
                    ) : (
                      <Plus size={12} weight="bold" />
                    )}
                    Attach
                  </button>
                  <input
                    ref={fileInputRef}
                    type="file"
                    className="hidden"
                    onChange={e => {
                      const f = e.target.files?.[0]
                      if (f) void onAttachFile(f)
                      e.target.value = '' // allow re-selecting the same file
                    }}
                  />
                </>
              )}
              {attachments.length === 0 && sent && (
                <span className="text-2xs text-ink-muted">No attachments</span>
              )}
            </div>
            {attError && <p className="mt-1 text-2xs text-red">{attError}</p>}
          </div>
        )}
        {graphDegraded && !sent && (
          <p className="text-2xs text-ink-muted" data-testid="graph-degraded">
            Mail status delayed (Microsoft)
          </p>
        )}

        {/* Conversation-lens tail: replies newer than this card's native
            message, collapsed — the canonical "what happened after" edge. */}
        {since.length > 0 && <ThreadSince messages={since} />}

        <CardFooter>
          {sent && (
            <ReplySplitButton taskNumber={taskNumber} draftId={draftId} meta={meta} />
          )}
          {sent ? (
            isReceived ? (
              // Someone ELSE's message on display — "Sent" here read as if
              // The owner sent it. Neutral provenance pill instead.
              <StatePill tone="blue" size="md" className="shrink-0 whitespace-nowrap">
                <CheckCircle size={14} weight="fill" />
                Received
              </StatePill>
            ) : (
              <StatePill tone="green" size="md" className="shrink-0 whitespace-nowrap">
                <CheckCircle size={14} weight="fill" />
                Sent
              </StatePill>
            )
          ) : (
            <>
              {onDiscard && (
                <button
                  type="button"
                  onClick={handleDiscard}
                  disabled={discarding || sending}
                  className={clsx(
                    'mr-auto inline-flex items-center gap-1.5 rounded-pill px-3 py-1.5 text-2xs font-medium uppercase tracking-wide',
                    'text-ink-muted transition-colors hover:bg-bubble hover:text-red',
                    'focus:outline-none focus-visible:ring-2 focus-visible:ring-red/40',
                    discarding ? 'cursor-wait opacity-60' : '',
                  )}
                >
                  <Trash size={14} weight="bold" />
                  {discarding ? 'Discarding…' : 'Discard'}
                </button>
              )}
              <ScheduleControl
                taskNumber={taskNumber}
                draftId={draftId}
                disabled={sending || discarding}
                initialScheduledAt={schedAt}
                beforeSchedule={async () => {
                  if (debounceRef.current) window.clearTimeout(debounceRef.current)
                  if (!(await commit(form))) throw new Error('Could not save your changes')
                  return displayed()
                }}
                onScheduledChange={at => {
                  schedLocalRef.current = Date.now()
                  setSchedAt(at)
                }}
              />
              <AccentButton
                weight="medium"
                uppercase
                hover="none"
                onClick={handleSend}
                disabled={sending || discarding}
                className={clsx(
                  'transition-colors duration-[var(--duration-base)] ease-humanist',
                  'focus:outline-none focus-visible:ring-2 focus-visible:ring-blue focus-visible:ring-offset-2 focus-visible:ring-offset-paper',
                  sending ? 'cursor-wait opacity-60' : 'hover:brightness-110',
                )}
              >
                <PaperPlaneTilt size={14} weight="fill" />
                {sending ? 'Sending…' : 'Send'}
              </AccentButton>
            </>
          )}
        </CardFooter>
      </article>
      {sendError && <p className="ml-12 mt-1 text-2xs text-red">{sendError}</p>}
    </div>
  )
}

/* ---------------------------------------------------------------------- */

function SaveIndicator({ state }: { state: SaveState }) {
  if (state.kind === 'saving') {
    return (
      <span className="inline-flex items-center gap-1 text-2xs text-ink-muted" aria-live="polite">
        <CircleNotch size={12} weight="bold" className="animate-spin" />
        Saving…
      </span>
    )
  }
  if (state.kind === 'saved') {
    return (
      <span className="inline-flex items-center gap-1 text-2xs text-green" aria-live="polite">
        <CheckCircle size={12} weight="fill" />
        Saved
      </span>
    )
  }
  if (state.kind === 'error') {
    return (
      <span className="inline-flex items-center gap-1 text-2xs text-red" role="alert" title={state.message}>
        <WarningCircle size={12} weight="fill" />
        Couldn't save
      </span>
    )
  }
  return null
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-baseline gap-3 py-2">
      <span className="w-14 shrink-0 text-2xs uppercase tracking-wide text-ink-muted">{label}</span>
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">{children}</div>
    </div>
  )
}

/** Read-only recipient chips, shown once the draft is sent (the editable
 *  ContactPillInput is swapped out at that point). */

/** Bring a thread row into view once it has rendered (the reply card may
 *  only appear after the reload the tap triggered) and pulse it briefly so
 *  the eye lands on it. Gives up quietly after ~4s. */
function revealCard(rowId: string) {
  const started = Date.now()
  const tick = () => {
    const el = document.querySelector<HTMLElement>(`[data-mid="${CSS.escape(rowId)}"]`)
    if (el) {
      el.scrollIntoView({ block: 'center', behavior: 'smooth' })
      el.animate(
        [{ boxShadow: '0 0 0 2px rgba(56,189,248,0.7)' }, { boxShadow: '0 0 0 2px rgba(56,189,248,0)' }],
        { duration: 1400, easing: 'ease-out' },
      )
      return
    }
    if (Date.now() - started < 4000) window.setTimeout(tick, 150)
  }
  tick()
}

/** Reply / Reply-all / Forward split button on rendered (sent/received)
 *  email cards — the owner's spec. Main tap = smart default (reply-all
 *  when the thread has multiple people); the caret opens the full menu.
 *  Recipients + quoted chain are computed by Exchange server-side. The reply
 *  card renders directly under this one (TaskChatPage pins `reply_to` rows)
 *  and a repeat tap scrolls to it instead of creating another. */
function ReplySplitButton({
  taskNumber,
  draftId,
  meta,
}: {
  taskNumber: number | string
  draftId: string
  meta: DraftMeta | undefined
}) {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState<string | null>(null)
  const [menuAt, setMenuAt] = useState<{ top: number; left: number } | null>(null)
  const rootRef = useRef<HTMLDivElement>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  useKeepOnScreen(menuRef, open)

  const others = [...toRecipients(meta?.to), ...toRecipients(meta?.cc)].map(r => r.value)
    .filter(a => a.toLowerCase() !== SELF.email.toLowerCase())
  const smartDefault: 'reply' | 'reply_all' = others.length > 1 ? 'reply_all' : 'reply'

  useEffect(() => {
    if (!open) return
    const away = (e: Event) => {
      const t = e.target as Node
      if (menuRef.current?.contains(t) || rootRef.current?.contains(t)) return
      setOpen(false)
    }
    document.addEventListener('mousedown', away)
    document.addEventListener('touchstart', away)
    return () => {
      document.removeEventListener('mousedown', away)
      document.removeEventListener('touchstart', away)
    }
  }, [open])

  const [failMsg, setFailMsg] = useState('')
  const fire = async (mode: 'reply' | 'reply_all' | 'forward') => {
    setOpen(false)
    setBusy(mode)
    setFailMsg('')
    try {
      const res = await replyFromCard(taskNumber, draftId, mode)
      if (!res.reused) window.dispatchEvent(new CustomEvent('echo-thread-reload'))
      if (res.row_id != null) revealCard(String(res.row_id))
    } catch (e) {
      // NEVER fail silently (a tap that 404s must
      // say so). Say it broke, in place, with the reason we have.
      setFailMsg(e instanceof Error && e.message ? `Couldn't create the draft — ${e.message}` : "Couldn't create the draft — try again.")
    } finally {
      setBusy(null)
    }
  }

  const askNeo = () => {
    setOpen(false)
    const subj = typeof meta?.subject === 'string' ? meta.subject : 'this email'
    window.dispatchEvent(
      new CustomEvent('echo-compose-insert', {
        detail: { text: `Draft a reply to "${subj}" — ` },
      }),
    )
  }

  const toggleMenu = () => {
    if (!open && rootRef.current) {
      const r = rootRef.current.getBoundingClientRect()
      setMenuAt({ top: r.top - 8, left: Math.max(8, r.left) })
    }
    setOpen(o => !o)
  }

  const label = smartDefault === 'reply_all' ? 'Reply all' : 'Reply'
  return (
    <div ref={rootRef} className="mr-auto inline-flex shrink-0 flex-wrap items-center gap-2">
      {failMsg && <span className="order-last w-full whitespace-normal text-2xs text-red">{failMsg}</span>}
      <span className="inline-flex overflow-hidden rounded-pill border border-blue/40">
      <button
        type="button"
        disabled={busy != null}
        onClick={() => fire(smartDefault)}
        className={clsx(
          'inline-flex items-center gap-1.5 bg-blue-soft px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-blue-deep',
          'transition-colors hover:brightness-110 focus:outline-none',
          busy ? 'cursor-wait opacity-60' : '',
        )}
      >
        {smartDefault === 'reply_all'
          ? <ArrowBendDoubleUpLeft size={14} weight="bold" />
          : <ArrowBendUpLeft size={14} weight="bold" />}
        {busy ? 'Creating…' : label}
      </button>
      <button
        type="button"
        aria-label="More reply options"
        aria-expanded={open}
        disabled={busy != null}
        onClick={toggleMenu}
        className="border-l border-blue/30 bg-blue-soft/60 px-2 py-1.5 text-blue-deep transition-colors hover:brightness-110 focus:outline-none"
      >
        <CaretDown size={12} weight="bold" />
      </button>
      </span>
      {open && menuAt &&
        createPortal(
          <div
            ref={menuRef}
            style={{ position: 'fixed', top: menuAt.top, left: menuAt.left, transform: 'translateY(-100%)' }}
            className="z-[95] w-56 overflow-hidden rounded-card border border-line bg-paper shadow-lift"
          >
            {([
              ['reply', 'Reply', <ArrowBendUpLeft key="i" size={14} weight="bold" />, 'sender only'],
              ['reply_all', 'Reply all', <ArrowBendDoubleUpLeft key="i" size={14} weight="bold" />, 'everyone on thread'],
              ['forward', 'Forward', <ArrowBendUpRight key="i" size={14} weight="bold" />, 'pick recipients'],
            ] as const).map(([mode, lbl, icon, hint]) => (
              <button
                key={mode}
                type="button"
                onClick={() => fire(mode)}
                className="flex w-full items-center gap-2 px-3 py-2 text-left text-[13px] text-ink transition-colors hover:bg-bubble"
              >
                {icon}
                {lbl}
                <span className="ml-auto text-2xs text-ink-muted">{hint}</span>
              </button>
            ))}
            <button
              type="button"
              onClick={askNeo}
              className="flex w-full items-center gap-2 border-t border-line px-3 py-2 text-left text-[13px] text-ink transition-colors hover:bg-bubble"
            >
              <Sparkle size={14} weight="bold" />
              Ask Neo to draft it
              <span className="ml-auto text-2xs text-ink-muted">with context</span>
            </button>
          </div>,
          document.body,
        )}
    </div>
  )
}

function StaticRecipients({ recipients }: { recipients: Recipient[] }) {
  if (recipients.length === 0) return <span className="text-2xs text-ink-muted">—</span>
  return (
    <>
      {recipients.map(r => {
        const person = personFromName(r.value.split('@')[0], { email: r.value, id: `ro_${r.value}` })
        return (
          <ContactChip key={r.value} label={r.value} email={r.value}>
            <span className="inline-flex min-w-0 items-center gap-1.5 rounded-pill bg-bubble px-2 py-0.5 text-2xs font-medium text-ink">
              <Avatar person={person} size="xs" />
              <span className="min-w-0 break-all">{r.value}</span>
            </span>
          </ContactChip>
        )
      })}
    </>
  )
}
