/**
 * Typed client for the Neo JSON API.
 *
 * Contract (all under /api, same-origin, session-cookie auth):
 *   GET  /api/tasks
 *   GET  /api/tasks/{n}
 *   POST /api/tasks/{n}/messages            { body }
 *   GET  /api/tasks/{n}/messages?since={id}
 *   PATCH /api/tasks/{n}/drafts/{draft_id}  { to?, cc?, subject?, body? }
 *   POST /api/tasks/{n}/drafts/{draft_id}/send
 *   POST /api/tasks/{n}/actions/{action_id}/confirm
 *
 * A 401 {"error":"unauthenticated"} means the browser session is not logged
 * in → we bounce to /login (the Jinja app's login page). Other non-2xx
 * responses throw an ApiError the UI can surface.
 */
import { GET_TIMEOUT_MS, limitedFetch } from './fetchLimit'
import { noteTasks } from './knownTasks'
import { setAssistantName } from './brand'
import { setOwnHosts } from './ownOrigins'
import { oversizeUploadError, setMaxUploadMb, uploadTooLargeCopy } from './uploadLimit'
import { rememberLogin, forgetLogin, signedOutRedirect } from './loginHint'
import { clearPaintCache, notePaintUser } from './paintCache'
import type { PhoneNumberRow, VerifyChannel } from './phoneNumbers'
import type { OwnerFlags } from './legacyNames'

const API_BASE = '/api'

/** Stable src for INLINE rendering of a task attachment. The backend signs
 *  attachment URLs with a TIMESTAMPED `?sig` (so links open outside the
 *  session) — but the timestamp makes the URL different on every fetch, which
 *  busts the browser's image cache and re-downloads every image on each tab
 *  switch (and the late loads reflow the thread). Inside the app we're
 *  session-cookie-authed, so <img> can use the bare URL and actually HIT the
 *  server's `immutable` cache. Keep the SIGNED url for click-out hrefs. */
export function stableAttachmentSrc(url: string): string {
  const m = /^(?:https?:\/\/[^/]+)?(\/api\/tasks\/\d+\/attachments\/[^?#]+)(?:\?(.*))?$/.exec(url)
  if (!m) return url
  const params = new URLSearchParams(m[2] ?? '')
  params.delete('sig')
  const rest = params.toString()
  return rest ? `${m[1]}?${rest}` : m[1]
}

export { attachmentDownloadHref, attachmentFileName } from './attachmentUrl'

export type SurfaceKey = string

export type Surface = {
  key: SurfaceKey
  label: string
  enabled: boolean
}

export type TaskStatus = string // 'pending' | 'done' | 'idle' | ...
export type TaskKind = string

export type TaskShare = { email: string; name?: string | null; initials?: string }

export type TaskSummary = {
  task_number: number
  title: string
  status: TaskStatus
  task_kind?: TaskKind
  last_active_at?: string | null
  surfaces?: Surface[]
  summary?: string
  /** New messages from Neo/others the viewer hasn't seen — drives the tab
   *  dot and the Home inbox; clears once the thread is opened. */
  unread?: boolean
  /** The thread is actually waiting on YOU: a card in it still wants a tap
   *  (approve / cart / connect / secret / schedule / confirm). Drives the
   *  task-list ring — `unread` over-claimed it badly. */
  needs_you?: boolean
  /** Task was shared with the viewer (they don't own it). */
  shared_with_me?: boolean
  /** Who the thread is shared with (the list's people chip).
   *  Absent when it isn't shared. `initials` come from the sharee's display
   *  name when known, else their email. */
  shares?: TaskShare[]
  /** Thread-header form (detail endpoint): bare sharee emails. */
  shared_with?: string[]
  /** Real org-logo data URI from the federated icon pipeline; null → emoji. */
  icon_url?: string | null
  /** True for a meeting that was never captured — render a blank tile. */
  blank?: boolean
  /** Apps Neo used on this task (accumulated), for the tools-used strip. */
  tools?: ToolChip[]
  /** True once a human edited the summary — AI won't overwrite it. */
  summary_locked?: boolean
  /** Per-task model override id ("" = the server default, see resolve_model). */
  model?: string
  /** Per-thread runtime override ("" = Neo's loop, the default; "claude_code"
   *  is a testing-only escape hatch onto the old harness). */
  runtime?: string
  /** Self-driving (the steering wheel): while on, Neo parks its suggested
   *  next message from you as an approval card every self_driving_mins. */
  self_driving?: boolean
  self_driving_mins?: number
  /** "drafts" (tap to send) | "auto" (Full Autopilot — rainbow wheel + road
   *  overlay; eligible for auto-approve-commits, never sends a message on
   *  its own) | null when off. */
  self_driving_mode?: 'drafts' | 'auto' | null
  /** Per-thread autopilot settings — what the wheel's panel edits.
   *  max_streak 0 means "inherit the global ceiling". */
  self_driving_max_streak?: number
  self_driving_on_seat?: boolean
  self_driving_resume?: boolean
  /** Armed but paused because the owner's Claude seat hit its limit. */
  self_driving_suspended?: boolean
  self_driving_persona?: AutopilotPersona | ''
  self_driving_prompt?: string
  self_driving_prompt_edited?: boolean
  /** Full Autopilot only: auto-approve this thread's own selfmod cards
   *  without a tap. Default off. */
  self_driving_auto_commit?: boolean
  /** Meeting-prep task (auto-created from a calendar event). Drives the
   *  authoritative "Meetings" filter + the "Today" filter. */
  is_meeting?: boolean
  /** Scheduled meeting start (epoch ms) — for the Today filter + sort. */
  meeting_start?: number | null
  /** Messages in the thread so far (kind='message' rows). */
  msg_count?: number
  /** Running spend for this thread in USD, across every turn + worker it has
   *  run. Server-computed from the CLI's own per-turn accounting. */
  cost_usd?: number
  cost_turns?: number
  /** Lifecycle: 'prep' | 'verified' | 'post' | 'done'. */
  meeting_stage?: string | null
  /** Where the thread sits: live, in the Archive, or in the Deleted bin. */
  lifecycle?: ThreadLifecycle
  archived_at?: number
  deleted_at?: number
  /** Deleted tab only: whole days before the auto-purge hard-deletes it. */
  purge_in_days?: number | null
  /** Starred tasks pin to the top of the (non-search) task list. Never
   *  affects search result ordering. */
  starred?: boolean
}

/** A thread is live, archived (kept forever, out of the way), or deleted
 *  (in the bin, hard-deleted after `purge_after_days`). */
export type ThreadLifecycle = 'active' | 'archived' | 'deleted'

/** One action applied to one or many threads. 'purge' is irreversible. */
export type LifecycleAction = 'archive' | 'delete' | 'restore' | 'purge'

/** One app in the tools-used strip. */
export type ToolChip = { key: string; label: string; icon_url?: string | null }

export type MessageKind = 'message' | 'progress' | 'tool_call' | 'draft' | 'action_confirm' | 'connect' | 'secret' | 'call'

/** One input on a SECRET_CARD. `secret: true` renders a masked password field. */
export type SecretField = {
  key: string
  label?: string
  secret?: boolean
  optional?: boolean
  placeholder?: string
  default?: string
}

/** SECRET_CARD descriptor — an inline card where the owner types a credential that
 *  the model must never see. Carries NO values; the browser POSTs what the owner
 *  types straight to the backend writer. */
export type SecretMeta = {
  card_id?: string
  title?: string
  reason?: string
  fields?: SecretField[]
  /** Where the value lands (creds_file / vault / env) — descriptor only. */
  target?: Record<string, unknown>
}

/** Reconnect-card metadata — emitted when Neo can't use a connection because
 *  its auth broke. Rendered as a one-tap "Reconnect" card. */
export type ConnectMeta = {
  slug?: string
  provider?: string
  display_name?: string
  reason?: string
  account?: string
  /** OAuth start route to navigate to for reconnection. */
  start_route?: string
}

/** Arbitrary draft metadata — shape depends on the draft type (email/slack/
 *  calendar). We render defensively from whatever fields are present. */
export type DraftMeta = Record<string, unknown> & {
  type?: string // 'email' | 'slack' | 'calendar' | ...
  /** type:'thread' — the OTHER task this hub card points at, and Neo's
   *  suggested next step for it. Everything else the card shows is fetched
   *  live from /tasks/{task}/threadcard, never stored here. */
  task?: number
  note?: string
  /** type:'app' — the Neo app this card points at. Only the slug is stored;
   *  name/version/updated are read live from /api/apps/{slug}/summary, because
   *  an app is edited in place and a version in a message goes stale. */
  slug?: string
  display_name?: string
  /** type:'otp' — the vault entry whose live authenticator code the card
   *  shows. Only the id is stored; the code is fetched per viewer from
   *  /api/vault/{id}/otp (owner-only). */
  vault_id?: string | number
  /** type:'progress' — a live status bar for a long-running job. `source`
   *  (same-origin path) or `file` (an attachment of this task) names a JSON
   *  feed that the card re-fetches on a timer; nothing is copied into meta.
   *  See components/live/ProgressCard.tsx for the feed shape. */
  source?: string
  file?: string
  poll_secs?: number
  headline?: string
  stages?: unknown[]
  stats?: unknown[]
  to?: unknown
  cc?: unknown
  subject?: string
  body?: string
  channel?: string
  /** Buffer drafts: which social channels to publish to (service names, e.g.
   *  ['linkedin','x','facebook']). */
  channels?: string[]
  /** Buffer drafts: a public image URL attached to the post. */
  image?: string
  image_url?: string
  date?: string
  time?: string
  title?: string
  attendees?: unknown
  /** Video-conferencing provider for a calendar invite: none | teams | meet. */
  video_provider?: 'none' | 'teams' | 'meet'
  send_as?: 'echo' | 'user'
  /** REAL sender of a displayed existing message (received/sent). When set,
   *  the From row renders THIS verbatim — never the send_as-derived self
   *  (a received email once showed "From: the owner" on a sender's own message). */
  from?: string
  from_name?: string
  /** Conversation-lens identity: the email thread this card belongs to, and
   *  which message is native to this card's chronological position. */
  conversation_key?: string
  native_message_id?: string
  // Set true by the send path once the draft has been sent — the card seeds
  // its "Sent" state from this so it persists across reloads/navigation.
  sent?: boolean
  sent_at?: number
  /** Card ids this card replaces: a revision that re-created the provider
   *  draft leaves an older card for the SAME email under a different id. The
   *  thread renders only the replacement. */
  supersedes?: string[]
  /** Set on the retired card, naming the card that replaced it. */
  superseded_by?: string
  superseded_at?: number
}

export type Msg = OwnerFlags & {
  id: number | string
  kind: MessageKind
  source?: string
  /** A non-owner human participant (e.g. a teammate replying in Slack). When
   *  true, `author_name` holds their display name so the UI labels the bubble
   *  with who actually spoke instead of misattributing it to the owner or Neo. */
  is_participant?: boolean
  /** A fired reminder (author 'reminder'): Neo's own scheduled ping.
   *  Renders as the reminder chip, never as a user or Neo bubble. */
  is_reminder?: boolean
  author_name?: string | null
  /** Set when another task's agent posted this message (author "task:<n>"):
   *  the origin task number. The bubble's name links back to that task. */
  author_task?: number | null
  body?: string
  created_at?: number
  // tool_call
  tool_name?: string
  tool_args?: unknown
  tool_output?: string
  // draft
  draft_id?: string
  draft_meta?: DraftMeta
  // action_confirm
  action_id?: string
  confirmed?: boolean
  /** Apps Neo used on THIS reply's turn — rendered as a per-reply footer. */
  tools?: ToolChip[]
  /** Files the user attached to this message (the owner messages only) — each
   *  points at the task-scoped serving endpoint for preview/download. */
  attachments?: { name: string; url: string; public?: boolean }[]
  /** Emoji reactions on this message, aggregated server-side. Absent/empty
   *  when nobody has reacted. */
  reactions?: ReactionSummary[]
  /** Thumbs up/down feedback rows on this message (the debugging widget).
   *  Absent/empty when nobody has rated it. */
  feedback?: FeedbackSummary[]
  /** Set when the author edited this message after sending it:
   *  when, and the prior versions (oldest first, as displayed text). */
  edited_at?: number
  edits?: { body: string; edited_at: number }[]
}

export type FeedbackSummary = {
  /** Rater identity (email). */
  rater: string
  verdict: 'up' | 'down'
  /** True when the signed-in viewer is the rater. */
  mine: boolean
}

export type ReactionSummary = {
  emoji: string
  count: number
  /** Reactor identities (emails, or the literal "echo") — shown on hover. */
  reactors: string[]
  /** True when the signed-in viewer is one of the reactors. */
  mine: boolean
}

export type TaskDetail = {
  /** True when ?tail=N trimmed older history the client can page in. */
  has_more_before?: boolean
  task: TaskSummary
  messages: Msg[]
  last_id: number | string | null
  is_live: boolean
  /** Actionable cards still awaiting a human that fell OUTSIDE the tail
   *  window (server-computed, deterministic). The thread renders NO strip
   *  for these (the feature needs no UI
   *  element) — a re-emitted card marker now moves its row to the bottom
   *  of the thread server-side, so emission itself puts it on screen. The
   *  field stays for non-strip consumers (diagnostics, future native). */
  pending_cards?: Msg[]
}

export type MessagesPage = {
  messages: Msg[]
  last_id: number | string | null
  is_live: boolean
  /** Current task status, so the header pill resolves working→done live. */
  status?: string | null
  /** Tools-used chips, so the header strip fills in live as Neo uses apps. */
  tools?: ToolChip[]
  /** Live narration from the run transcript — what Neo is doing right now. */
  activity?: { kind: string; label: string; idle_secs: number } | null
  /** Bumps whenever a reaction changed on this task — a since-id message
   *  poll alone never notices that (no new message row), so the client
   *  diffs this against its last-seen value to know when to refetch. */
  reactions_version?: number
  /** Same idea for message EDITS: bumps when any message in this task was
   *  edited, so the client refetches the edited rows it already holds. */
  edits_version?: number
  /** Live header title/summary — Neo rewrites them mid-thread. */
  title?: string | null
  summary?: string | null
}

export class ApiError extends Error {
  status: number
  payload: unknown
  /** The server's MACHINE code (`empty_body`, `draft_not_found`, …), kept
   *  separate from `message` — which is now human copy and must never be
   *  string-matched. Branch on `code`. */
  code?: string
  constructor(status: number, message: string, payload?: unknown, code?: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.payload = payload
    this.code = code
  }
}

/** Neo is behind nginx, so a promotion restart answers 502/503 for a few
 *  seconds. That read as "Neo is broken" (
 *  "notify users in the error message that server is updating, please retry
 *  in 1-2 minutes"). One honest line covers both a restart and a dropped
 *  connection — we cannot tell them apart from here, and guessing wrong in
 *  either direction is worse than the ambiguity. */
const UNREACHABLE_COPY =
  'Neo is updating or briefly unreachable — please retry in a minute or two.'

/** Machine code → the sentence a person should read. A raw slug in a red
 *  banner ("empty_body") tells the user nothing they can act on, and that is
 *  exactly what the iPad showed during the upload failures. */
const ERROR_COPY: Record<string, string> = {
  empty_body: 'Type a message, or attach a file, before sending.',
  upload_incomplete:
    "Your message didn't finish uploading — check your connection and resend.",
  upload_too_large: 'That upload is too large. Try a smaller file, or fewer at once.',
  upload_empty:
    "Your attachments arrived empty. Pick them again and resend.",
  // _not_found() covers ~60 different resources in api.py (threads, drafts,
  // attachments, apps…), so this stays deliberately unspecific — naming the
  // wrong thing is worse than naming none.
  not_found: "Neo couldn't find that — it may have been deleted.",
  unauthenticated: 'Your session expired. Reload the page to sign in again.',
  forbidden: "You don't have access to that.",
  ai_permission:
    'Nothing was sent. Neo needs your permission first: Settings, General, AI companies.',
  turn_too_long: 'That message is too long to send in one go.',
  bad_message_id: "Neo couldn't find the message that refers to.",
  card_changed:
    'Nothing was sent. This card changed since you last saw it. Look at it again, then send.',
  message_not_in_task: "That message isn't part of this thread.",
}

/** Human copy for a failed response: the server's own `detail` if it wrote
 *  one, else our copy for the code, else the error string ONLY when it reads
 *  like a sentence rather than a slug, else a plain fallback. */
function errorMessage(status: number, code: string, detail: string): string {
  if (detail) return detail
  if (ERROR_COPY[code]) return ERROR_COPY[code]
  // A machine slug is snake_case with no spaces — never show one.
  if (code && /\s/.test(code)) return code
  return `Something went wrong (${status}). Please try again.`
}

let signedOutRedirecting = false

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response
  try {
    // FormData bodies must NOT carry a manual Content-Type — the browser sets
    // multipart/form-data + the boundary itself. Only JSON string bodies get
    // the explicit application/json header.
    const isFormData =
      typeof FormData !== 'undefined' && init?.body instanceof FormData
    res = await limitedFetch(`${API_BASE}${path}`, {
      credentials: 'include',
      headers: {
        Accept: 'application/json',
        ...(init?.body && !isFormData ? { 'Content-Type': 'application/json' } : {}),
        ...(init?.headers ?? {}),
      },
      ...init,
    })
  } catch (err) {
    // Network / CORS failure — including the seconds a promotion restart is
    // in. "Failed to fetch" is the browser talking to itself; say what the
    // user should DO instead. The abort path keeps its own copy: callers that
    // set a signal (postMessage's send timeout) rethrow AbortError first.
    if ((err as { name?: string } | null)?.name === 'AbortError') throw err
    throw new ApiError(0, UNREACHABLE_COPY, undefined, 'network_error')
  }

  if (res.status === 401) {
    // The session is gone: "since login" ends here, so the last-state
    // snapshots go with it (never paint them for whoever signs in next).
    clearPaintCache()
    // Not logged in — hand off to the existing Jinja login page, carrying the
    // remembered Microsoft account so it can sign straight back in (loginHint.ts).
    // ONE redirect per page: every in-flight call 401s at once on a cold
    // signed-out load, and each assignment restarts the navigation.
    if (!signedOutRedirecting) {
      const target = signedOutRedirect(window.location.pathname)
      if (target) { signedOutRedirecting = true; window.location.href = target }
    }
    // Return a never-resolving promise so callers don't flash an error
    // state during the redirect.
    return new Promise<T>(() => {})
  }

  if (!res.ok) {
    let payload: unknown
    try {
      payload = await res.json()
    } catch {
      /* ignore non-JSON error bodies */
    }
    // Prefer the human-readable `detail` (e.g. "grant Mail.Send…") over the
    // machine `error` code ("send_failed"), so the UI shows the explanation the
    // server bothered to write instead of a cryptic slug. When there is no
    // detail, ERROR_COPY supplies the sentence — the code itself never reaches
    // a banner, but it DOES reach `.code` for callers that branch on it.
    const obj =
      payload && typeof payload === 'object' ? (payload as Record<string, unknown>) : undefined
    const detail =
      obj && typeof obj.detail === 'string' ? obj.detail.trim() : ''
    const code = obj && typeof obj.error === 'string' ? obj.error.trim() : ''
    // 502/503/504 come from nginx while the app is restarting — a promotion,
    // not a bug. Overrides any proxy-authored HTML error body.
    // 413 from nginx is an HTML page, so it never carried our
    // upload_too_large code and read "Something went wrong (413). Please try
    // again." — an invitation to resend 138 MB that fails the same way
    // (16 resends in 8 minutes).
    const msg =
      res.status === 502 || res.status === 503 || res.status === 504
        ? UNREACHABLE_COPY
        : res.status === 413 && !detail
          ? uploadTooLargeCopy()
          : errorMessage(res.status, code, detail)
    throw new ApiError(res.status, msg, payload, code || undefined)
  }

  // 204 / empty body
  if (res.status === 204) return undefined as T
  return (await res.json()) as T
}

/* --------------------------------- API --------------------------------- */

/** A skill = a unit of Neo's per-user behavior memory (skills_loader). */
export type Skill = {
  name: string
  title: string
  scope: 'global' | 'user' | string
  user?: string | null
  applies_to: string[]
  priority: number
  enabled: boolean
  disabled_by_user: boolean
  summary: string
  body: string
}

/* ----------------------------------- Home ---------------------------------- */

/**
 * A unified-task row as projected by `neo_aggregator` (the same rows the
 * server-rendered Home + Tasks views render). One row per object across
 * Neo / ClickUp / Slack / Calendar / meetings, so fields are intentionally
 * loose — we render defensively from whatever a given source supplies.
 */
export type HomeRow = {
  source: string // 'echo' | 'clickup' | 'slack' | 'calendar' | 'readai'
  id: string
  title: string
  status: string
  owner?: string
  freshness?: string | null // ISO timestamp
  freshness_raw?: number | null // epoch seconds
  url?: string
  task_number?: number | null
  kind?: string | null
  summary?: string
  last_active_at?: string | number | null
}

/** A per-source error annotation: source key → sanitized message. */
export type SourceErrors = Record<string, string>

/** Shape of GET /api/home (mirrors `neo_aggregator.home_summary`). */
export type HomeSummary = {
  tasks_in_flight: number
  drafts_pending: number
  meetings_today: number
  new_since_triage: number
  recent: HomeRow[]
  /** Today's real (titled) meetings, soonest first. */
  meetings?: HomeRow[]
  /** Persisted, prioritized triage inbox (also fetched standalone via getTriage). */
  triage?: TriagePayload
  task_errors: SourceErrors
}

export function getHome(signal?: AbortSignal): Promise<HomeSummary> {
  return request('/home', { signal })
}

/** One BUILT-IN Home tile this viewer may add (and read data through).
 *  scope "user" tiles render the viewer's own data; "org" tiles render
 *  org-private data and follow their governance app record's visibility. */
export type HomeTile = {
  id: string
  title: string
  subtitle?: string
}

/** The built-in tiles — the picker renders exactly this list, and the grid
 *  hides a stored card whose tile isn't in it. */
export function getHomeTiles(signal?: AbortSignal): Promise<{ tiles: HomeTile[] }> {
  return sharedGet('/home/tiles', signal)
}

/** The ORG DEFAULT Home layout: what a never-customized user
 *  (home_cards === null) sees. Filtered server-side for the viewer — a guest
 *  is never handed an app they can't view. `set` is
 *  false when no admin has saved one (cards is then the built-in [hello]). */
export type OrgHomeTemplate = { cards: HomeCard[]; set: boolean }

export function getOrgHomeTemplate(signal?: AbortSignal): Promise<OrgHomeTemplate> {
  return request('/org/home-template', { signal })
}

/** Admin only: save `cards` as the org default Home layout, or reset it to the
 *  built-in default with null. App cards not visible org-wide are dropped
 *  (`dropped`). */
export function putOrgHomeTemplate(cards: HomeCard[] | null): Promise<{
  ok: boolean
  set: boolean
  cards: HomeCard[]
  dropped: string[]
}> {
  return request('/org/home-template', { method: 'PUT', body: JSON.stringify({ cards }) })
}

/* --------------------------------- Triage --------------------------------- */

export type TriagePriority = 'high' | 'medium' | 'low'

/** A persisted, prioritized triage item written by the hourly triage run. */
export type TriageItem = {
  id: number
  priority: TriagePriority | string
  title: string
  summary: string
  source_kind: string // 'email' | 'task' | 'calendar' | 'readai' | 'drive' | 'other'
  source_ref: string // url or id or '/tasks/N'
  created_at: number | null
  expires_at: number | null // epoch seconds; null = kept (never expires)
  keep: number // 0 | 1
  // Present when this item is backed by a task (opened as a thread). Lets Home
  // show Neo's working-status cycler on rows it's actively handling.
  task_number?: number
  task_status?: string // 'pending' (working) | 'done' | ...
  task_last_msg_at?: number // epoch secs of the most recent message (recency key)
  /** Messages in the backing thread so far. */
  msg_count?: number
  /** Running spend for this thread in USD, across every turn + worker it has
   *  run. Server-computed from the CLI's own per-turn accounting. */
  cost_usd?: number
  cost_turns?: number
}

export type TriageCounts = { high: number; medium: number; low: number }

export type TriagePayload = { counts: TriageCounts; items: TriageItem[] }

export function getTriage(signal?: AbortSignal): Promise<TriagePayload> {
  return request('/triage', { signal })
}

/**
 * Coalesce identical in-flight dashboard GETs into ONE request.
 *
 * Home renders the same endpoint from several widgets at once; without this
 * every mount fires it again.
 *
 * Callers keep their own AbortSignal semantics — aborting one widget (on
 * unmount) rejects only THAT caller's promise and leaves the shared request
 * to finish for everyone else. The request itself is deliberately not
 * cancelled: it is a cheap read that another live widget is still waiting on.
 */
const _inflight = new Map<string, Promise<unknown>>()

function sharedGet<T>(path: string, signal?: AbortSignal): Promise<T> {
  let shared = _inflight.get(path) as Promise<T> | undefined
  if (!shared) {
    shared = request<T>(path)
    _inflight.set(path, shared)
    void shared
      .catch(() => {})
      .finally(() => {
        if (_inflight.get(path) === shared) _inflight.delete(path)
      })
  }
  if (!signal) return shared
  const joined = shared
  return new Promise<T>((resolve, reject) => {
    const onAbort = () =>
      reject(new DOMException('The operation was aborted.', 'AbortError'))
    if (signal.aborted) return onAbort()
    signal.addEventListener('abort', onAbort, { once: true })
    joined.then(resolve, reject).finally(() =>
      signal.removeEventListener('abort', onAbort),
    )
  })
}

export function dismissTriageItem(id: number): Promise<{ ok: boolean }> {
  return request(`/triage/${id}/dismiss`, { method: 'POST' })
}

/** Clear every open triage item in one stroke — optionally only the given
 *  priorities (the Home "clear all" respects the selected chip). */
export function dismissAllTriage(
  priorities?: string[],
): Promise<{ ok: boolean; dismissed: number }> {
  return request('/triage/dismiss-all', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ priorities: priorities ?? [] }),
  })
}

/** Open a triage item as a real task/thread (create-or-get, seeded with its
 *  context). Returns the task number to navigate to. */
export function openTriageItem(id: number): Promise<{ ok: boolean; task_number: number }> {
  return request(`/triage/${id}/open`, { method: 'POST' })
}

export function keepTriageItem(id: number): Promise<{ ok: boolean }> {
  return request(`/triage/${id}/keep`, { method: 'POST' })
}

/* ---------------------------------- Me ------------------------------------ */

/** Signed-in identity (GET /api/me). */
/** What the SPA may know about the org (GET /api/me → org). All configured
 *  values; empty strings / lists when the instance hasn't set them. */
export type OrgInfo = {
  assistant_name: string
  product_name: string
  /** The assistant's own mailbox ("" = not configured). */
  assistant_mailbox: string
  /** The org's own mail domains — recipients outside them are external. */
  internal_domains: string[]
  /** This instance's public base URL ("" = not configured). */
  public_base_url?: string
  /** Old hostnames this instance still answers on; a link to one is a link
   *  to THIS app (lib/ownOrigins.ts). */
  legacy_hosts?: string[]
  /** The org's display name ("" = not configured); labels this workspace in
   *  the account menu's workspace switcher. */
  org_name?: string
}

export type Me = {
  email: string; name: string; provider: string; role?: string
  /** Every identity signed in on this browser (multi-account). */
  accounts?: { email: string; name?: string; provider?: string }[]
  org?: OrgInfo
  /** This server's limits (NEO_MAX_UPLOAD_MB); see lib/uploadLimit.ts. */
  limits?: { max_upload_mb?: number }
}

export function getMe(signal?: AbortSignal): Promise<Me> {
  return request<Me>('/me', { signal }).then(me => {
    setAssistantName(me?.org?.assistant_name)
    setOwnHosts(me?.org?.public_base_url, me?.org?.legacy_hosts)
    setMaxUploadMb(me?.limits?.max_upload_mb)
    notePaintUser(me?.email)
    rememberLogin(me?.provider, me?.email)
    return me
  })
}

/** Does this role reach the admin-only surfaces (the Org tab and everything
 *  behind it)? The live role name is 'super_admin'; 'owner' is the legacy
 *  spelling that still counts. Two copies of this test had drifted and listed
 *  only owner/admin, which hid the Org tab from the very people who own the
 *  org — so it lives here once. */
export function isAdminRole(role: string | null | undefined): boolean {
  return role === 'super_admin' || role === 'owner' || role === 'admin'
}

/* ---------------------------- Organization ------------------------------- */

export type OrgMember = {
  email: string
  name: string | null
  role: 'super_admin' | 'owner' | 'admin' | 'member' | 'guest'
  provider: string | null
  is_primary: boolean
  /** A never-used "primary" row a test run left behind: removable by a super admin. */
  stray_primary?: boolean
  status: 'invited' | 'active'
  last_seen_at: number | null
  created_at: number | null
}
export type OrgDomain = { domain: string; added_by: string | null; added_at: number | null }
export type OrgSettings = {
  allow_all_signins: boolean
  updated_at: number | null
  /** The org's new-thread default model ('' = the server default, Opus 5). */
  default_model?: string
  default_self_driving?: boolean
  /** Model ids this org permits. [] means no restriction. */
  allowed_models?: string[]
  /** MB cap on EACH RAM-backed scratch dir of a private-network app (default 256). */
  app_scratch_max_mb?: number
}
/** What a UI may know about someone's Claude seat. Never the token. */
export type SeatStatus = {
  connected: boolean
  label?: string | null
  added_at?: number | null
  exhausted?: boolean
  exhausted_until?: number
  last_error?: string | null
  /** Only on a save: Anthropic confirmed the token works. */
  verified?: boolean
  /** Only on a save: why it is unverified (Anthropic unreachable). */
  verify_note?: string | null
}
export type SeatMeterRow = {
  turns: number
  input_tokens: number
  cost_usd: number
  rate_limited: number
}
export type SeatUsage = {
  since: number
  by_meter: Record<string, SeatMeterRow>
  rate_limit_events: Array<{
    ts: number; user_email: string | null
    task_number: number | null; detail: string | null
  }>
}

export function getOrgMembers(signal?: AbortSignal): Promise<{ members: OrgMember[]; removed_strays?: string[] }> {
  return request('/org/members', { signal })
}
export function restoreStrayMember(email: string): Promise<{ ok: boolean; email: string }> {
  return request(`/org/members/${encodeURIComponent(email)}/restore`, { method: 'POST' })
}
export function inviteMember(
  email: string, role: 'admin' | 'member',
): Promise<{ member: OrgMember; email_sent: boolean }> {
  return request('/org/members', { method: 'POST', body: JSON.stringify({ email, role }) })
}
export function setMemberRole(
  email: string, role: 'super_admin' | 'owner' | 'admin' | 'member' | 'guest',
): Promise<{ member: OrgMember }> {
  return request(`/org/members/${encodeURIComponent(email)}`, {
    method: 'PATCH', body: JSON.stringify({ role }),
  })
}
export function removeMember(email: string): Promise<{ ok: boolean; email: string; warning?: string }> {
  return request(`/org/members/${encodeURIComponent(email)}`, { method: 'DELETE' })
}
export function getOrgDomains(signal?: AbortSignal): Promise<{ domains: OrgDomain[] }> {
  return request('/org/domains', { signal })
}
export function addOrgDomain(domain: string): Promise<{ domains: OrgDomain[] }> {
  return request('/org/domains', { method: 'POST', body: JSON.stringify({ domain }) })
}
export function removeOrgDomain(domain: string): Promise<{ domains: OrgDomain[] }> {
  return request(`/org/domains/${encodeURIComponent(domain)}`, { method: 'DELETE' })
}
export function getOrgSettings(signal?: AbortSignal): Promise<OrgSettings> {
  return request('/org/settings', { signal })
}
export function setOrgAllowAll(allow_all_signins: boolean): Promise<OrgSettings> {
  return request('/org/settings', {
    method: 'PATCH', body: JSON.stringify({ allow_all_signins }),
  })
}
/** Super admin only: cap (MB, 64..4096) on each private-network app's
 *  RAM-backed scratch dir. */
export function setOrgAppScratchMaxMb(app_scratch_max_mb: number): Promise<OrgSettings> {
  return request('/org/settings', {
    method: 'PATCH', body: JSON.stringify({ app_scratch_max_mb }),
  })
}
/** Guest links — one org_config bool, super admin only
 *  (GET/PATCH /api/org/config both 403 for anyone else). */
export function getGuestLinksEnabled(signal?: AbortSignal): Promise<boolean> {
  return request<{ values: Record<string, unknown> }>('/org/config', { signal })
    .then(r => r.values?.guest_links_enabled === true)
}
export function setGuestLinksEnabled(on: boolean): Promise<boolean> {
  return request<{ values: Record<string, unknown> }>('/org/config', {
    method: 'PATCH', body: JSON.stringify({ guest_links_enabled: on }),
  }).then(r => r.values?.guest_links_enabled === true)
}
/** The settings that start closed on a new install, as they are in force now
 *  (super admin only). */
export type SafeDefaults = {
  caller_id_required: boolean
  update_record_days: string
}
export function getSafeDefaults(signal?: AbortSignal): Promise<SafeDefaults> {
  return request<{ effective: SafeDefaults }>('/org/config', { signal }).then(r => r.effective)
}
export function setSafeDefault(patch: Record<string, string | boolean>): Promise<SafeDefaults> {
  return request<{ effective: SafeDefaults }>('/org/config', {
    method: 'PATCH', body: JSON.stringify(patch),
  }).then(r => r.effective)
}
/** The org's Models area: which models anyone here may pick, and the default
 *  every new thread is born on. An empty list means no restriction. */
export function setOrgModels(
  patch: { allowed_models?: string[]; default_model?: string },
): Promise<OrgSettings> {
  return request('/org/settings', {
    method: 'PATCH', body: JSON.stringify(patch),
  })
}

/** Settings > Storage. Rows, texts and limits all come from the server. */
export type StorageRow = {
  key: string; kind: 'amount' | 'number' | 'switch'; label: string; help: string
  unit: string; min: number; max: number; value: string | number | boolean; text: string
  source: 'saved' | 'config' | 'default'; source_name: string
  meaning: string; reset_to: string; shipped: string
}
export type StorageRun = {
  at: number; freed_bytes: number; reason?: string
  by_kind: Record<string, { count: number; bytes: number }>
  items?: { kind: string; path: string; bytes: number }[]
  last_removal?: {
    at: number; freed_bytes: number; by_kind: Record<string, { count: number; bytes: number }>
  } | null
}
export type StorageView = {
  state: 'saved' | 'unset' | 'unreadable'; reason: string
  rows: StorageRow[]; explain: string[]; kept: string
  disk: { total: number; used: number; free: number }
  temp: {
    bytes: number | null; at: number | null; budget: number | null
    start: number | null; target: number | null; by_kind: Record<string, number>
  }
  threads: { name: string; bytes: number }[]
  running: boolean; preview: StorageRun | null; last: StorageRun | null
}
export function getStorage(signal?: AbortSignal): Promise<StorageView> {
  return request('/org/storage', { signal })
}
/** null puts a setting back to its default. */
export function setStorage(
  changes: Record<string, string | boolean | null>,
): Promise<StorageView> {
  return request('/org/storage', { method: 'PUT', body: JSON.stringify({ changes }) })
}
export function runStorage(what: 'preview' | 'clean'): Promise<{ started: boolean }> {
  return request(`/org/storage/${what}`, { method: 'POST' })
}

/** The organization's AI API key. Write-only: the server says whether one is
 *  set and where from, never the key. "server" = set in the server's own
 *  environment file, which wins over one saved here. */
export type OrgAiKey = { configured: boolean; source: '' | 'card' | 'server' }
export function getOrgAiKey(signal?: AbortSignal): Promise<OrgAiKey> {
  return request('/org/config/ai-key', { signal })
}
export function setOrgAiKey(api_key: string): Promise<OrgAiKey> {
  return request('/org/config/ai-key', { method: 'PUT', body: JSON.stringify({ api_key }) })
}

/** Seat-first billing. The token is write-only: it goes in here and no
 *  endpoint ever gives it back. */
export function connectSeat(token: string, label?: string): Promise<{ ok: boolean; seat: SeatStatus }> {
  return request('/settings/seat', {
    method: 'POST', body: JSON.stringify({ token, label }),
  })
}
export function disconnectSeat(): Promise<{ ok: boolean; seat: SeatStatus }> {
  return request('/settings/seat', { method: 'DELETE' })
}
export function getSeatUsage(days = 14, signal?: AbortSignal): Promise<SeatUsage> {
  return request(`/settings/seat/usage?days=${days}`, { signal })
}

export type TeamsChannel = {
  conversation_id: string
  name: string | null
  require_approval: boolean
  deliver_link: boolean
  deliver_card: boolean
  updated_at: number | null
}
export function getTeamsChannels(signal?: AbortSignal): Promise<{ channels: TeamsChannel[] }> {
  return request('/org/teams-channels', { signal })
}
export function setTeamsChannel(
  conversation_id: string,
  patch: Partial<Pick<TeamsChannel, 'require_approval' | 'deliver_link' | 'deliver_card'>>,
): Promise<{ channel: TeamsChannel }> {
  return request('/org/teams-channels', {
    method: 'PATCH', body: JSON.stringify({ conversation_id, ...patch }),
  })
}

/* ------------------------------- Settings -------------------------------- */

/** One card on the Home grid: a built-in widget id (triage, clients, …) or an
 *  app card ("app:<slug>"). size "lg" spans both columns on desktop. */
export type HomeCard = { id: string; size?: 'md' | 'lg' }

/** Per-user settings. draft_confirm_channels is the priority order of chat
 *  channels Neo uses to confirm an email draft; email is the fallback. */
export type UserSettings = {
  draft_confirm_channels: string[]
  /** Apps grid pins, in order: "builtin:<key>" | "neo:<slug>" | "conn:<id>". */
  pinned_apps?: string[]
  contacts_apps: string[]
  /** How this person left the first-run tour; "" = not seen yet. */
  onboarding_tour?: '' | 'done' | 'skipped'
  // Mirror new threads to these channels by default (multi-channel sync).
  mirror_default_slack: boolean
  mirror_default_teams: boolean
  // Keep echo@ on the Cc of emails Neo drafts for you (default false).
  email_cc_echo: boolean
  // Auto-create a prep thread for each upcoming calendar meeting (default true).
  meeting_prep_threads?: boolean
  // Per-account email footers: {"m365" | "google_<slug>": footer HTML}.
  // Added to mail Neo drafts/sends from that account, never to mail sent as
  // Neo. A partial PATCH merges server-side; "" deletes that account's footer.
  email_footers?: Record<string, string>
  // Start page: "" (Home), "tab:<route>", or "app:<slug>" (see lib/homepage.ts).
  homepage: string
  // What a NEW thread you start is born with. default_model is a ModelOption
  // id ("" = the server default); default_self_driving arms the steering
  // wheel at birth so you don't flip it on every thread.
  default_model: string
  default_self_driving: boolean
  // Home grid layout, server-side so it follows the person across devices.
  // null = never customized (the SPA shows its default built-in set). This is
  // layout only — app-card visibility is re-checked per request server-side.
  home_cards: HomeCard[] | null
  // Hello tile config: what the greeting calls you, and whether it shows the
  // next-meeting line / the "Needs you" strip. null = defaults (all on).
  hello_card: { name?: string; show_next?: boolean; show_chips?: boolean } | null
  // Hands-free ("auto") self-driving, account-level gate: off by default;
  // turning it on requires acknowledging the risks (Settings → New thread
  // defaults).
  // The ack timestamp is stamped server-side when the acknowledgment lands.
  selfdrive_full_enabled: boolean
  selfdrive_full_ack_at: number
  // Super admin only: approve the open selfmod cards in threads I own without
  // a tap, once the gate check passes.
  auto_ship_own_promotions?: boolean
  // Show the running dollar spend on the thread header and task-list rows.
  // Off by default: it's a diagnostic, not something every thread needs to
  // wear.
  show_thread_cost: boolean
  /** Thin task list: one Gmail-height line per thread. */
  task_list_thin?: boolean
  /** Hide bot threads from the root task list; search still finds them. */
  task_list_hide_bots?: boolean
  // RAINBOW ROAD: the rolling rainbow behind a Full Autopilot
  // thread. Default OFF server-side; optional here for older servers.
  rainbow_road?: boolean
  // HANDS-FREE CROSS-THREAD ALERTS: while hands-free runs in one
  // thread, briefly announce replies/cards landing in your OTHER threads.
  // Default ON server-side; optional here for older servers.
  handsfree_thread_alerts?: boolean
  // AUTO-SEND IN MIC MODE: a composer dictation that
  // ends counts down on the Send ring and sends. Default OFF server-side;
  // optional here for older servers.
  dictation_auto_send?: boolean
  // KEEP LISTENING AFTER AUTO-SEND: with auto-send
  // on, the composer mic re-arms after each auto-send (never speaks). Inert
  // while dictation_auto_send is off. Default OFF; optional for older servers.
  dictation_keep_listening?: boolean
  // VOICE MEDIA HOOKS: tell the person's subscribed
  // apps when Neo starts/stops speaking (lib/voiceHooks). Default OFF;
  // optional for older servers.
  voice_media_hooks?: boolean
  // "SENT" CHIME: the sound when a message goes hands-off
  // (lib/sentChime). Default ON; optional for older servers.
  sent_chime?: boolean
  // COLLAPSE REMINDERS: fired reminder chips show a
  // one-line preview and expand on tap. Default ON; optional for older servers.
  collapse_reminders?: boolean
  // SEAT-FIRST BILLING: run this person's own turns on their Anthropic seat
  // before the org API key. Needs a seat connected (POST /settings/seat) —
  // the server refuses this flag with error "no_seat" otherwise.
  seat_first: boolean
  // NOTIFICATION BELL. Whole-account on/off per delivery
  // channel ("inapp"/"email"/"slack") and per notification kind
  // ("mention"/"approval"/"reply"). A key ABSENT from the dict means ON —
  // the server defaults missing keys to true, so {} means "everything on",
  // not "everything off". PATCHing either key REPLACES that whole sub-dict
  // server-side, so read the current dict, merge your change in, and send
  // the full merged dict back (see SettingsPage's notifyChannels/
  // notifyEvents toggle handlers) rather than sending just the one key.
  notify_channels?: Record<string, boolean>
  notify_events?: Record<string, boolean>
}

/* ---------------------------- Thread channels ----------------------------- */

/** One channel connected to a thread. `kind` ∈ slack|teams|web; `removable` is
 *  false for the always-present web channel. */
export type TaskChannel = { kind: string; label: string; removable: boolean }

/** The channels a thread currently spans (messages fan out to all of them). */
export function getTaskChannels(
  taskNumber: number | string,
  signal?: AbortSignal,
): Promise<{ channels: TaskChannel[] }> {
  return request(`/tasks/${taskNumber}/channels`, { signal })
}

/** Connect a channel to a thread. */
export function connectChannel(
  taskNumber: number | string,
  kind: string,
  address?: Record<string, unknown>,
): Promise<{ ok: boolean }> {
  return request(`/tasks/${taskNumber}/channels`, {
    method: 'POST',
    body: JSON.stringify({ kind, ...(address ? { address } : {}) }),
  })
}

/** Disconnect a channel from a thread (web can't be removed). */
export function disconnectChannel(
  taskNumber: number | string,
  kind: string,
): Promise<{ ok: boolean }> {
  return request(`/tasks/${taskNumber}/channels/${encodeURIComponent(kind)}`, {
    method: 'DELETE',
  })
}

/** A member of a connected Teams conversation — for @mention picking on a Teams
 *  draft card. */
export type TeamsMember = { id: string; name: string; first: string }

/** Roster of the task's connected Teams conversation. */
export function getTeamsMembers(
  taskNumber: number | string,
  signal?: AbortSignal,
): Promise<{ members: TeamsMember[] }> {
  return request(`/tasks/${taskNumber}/teams-members`, { signal })
}

/** A directory person who could be added to the channel (for an @name that
 *  isn't a current member). `internal` = a tenant member (addable directly);
 *  `allowed_org` = internal OR from an approved partner org (invite as guest).
 *  Neither = external + not approved → blocked. */
export type TeamsCandidate = {
  name: string
  email: string
  internal?: boolean
  allowed_org?: boolean
}

/** Resolve a typed @name to real directory people, so the card can offer the
 *  right person to add (may be several to disambiguate). */
export function resolveTeamsPerson(
  taskNumber: number | string,
  q: string,
  signal?: AbortSignal,
): Promise<{ candidates: TeamsCandidate[] }> {
  return request(
    `/tasks/${taskNumber}/teams-members/resolve?q=${encodeURIComponent(q)}`,
    { signal },
  )
}

/** Add a person to the channel's team so an @mention actually pings them.
 *  Resolves with the added person, or throws with a precise reason (scope not
 *  consented, not in tenant, etc.). */
export function addTeamsMember(
  taskNumber: number | string,
  person: { email: string; name?: string },
  opts: { asOwner?: boolean; allowGuest?: boolean } = {},
): Promise<{
  ok: boolean
  already?: boolean
  guest?: boolean
  added: { name: string; email: string; role: string }
}> {
  return request(`/tasks/${taskNumber}/teams-members/add`, {
    method: 'POST',
    body: JSON.stringify({
      email: person.email,
      name: person.name,
      as_owner: opts.asOwner ?? false,
      allow_guest: opts.allowGuest ?? false,
    }),
  })
}

/** Transcribe a recorded audio clip to text (Deepgram, server-side). The blob
 *  goes as multipart; the `request` helper omits Content-Type for FormData. */
export function transcribeAudio(blob: Blob, mime: string): Promise<{ text: string }> {
  const fd = new FormData()
  const ext = mime.includes('mp4') || mime.includes('aac') ? 'mp4' : 'webm'
  fd.append('audio', blob, `recording.${ext}`)
  fd.append('mime', mime)
  return request('/transcribe', { method: 'POST', body: fd })
}

/** Text → a same-origin URL of the spoken MP3 (the play button on Neo's
 *  replies). The audio must be a SAME-ORIGIN src: the app's CSP has no
 *  media-src, so `default-src 'self'` applies to media and a blob:/data:
 *  source is refused by the browser (iOS Safari rejected the fetched blob
 *  with NotSupportedError — audio fetched fine, zero sound). The server
 *  stashes the MP3 briefly and the <audio> element GETs it like any file. */
export async function ttsAudioUrl(text: string): Promise<string> {
  const r = await request<{ url: string }>('/tts', {
    method: 'POST',
    body: JSON.stringify({ text, as_url: true }),
  })
  return r.url
}

/** Hands-free's word cursor: the same same-origin audio URL, plus the text the
 *  server actually spoke and (when ElevenLabs gave one) its per-character
 *  start times, so the word being read can be highlighted (lib/wordCursor).
 *  `alignment` is null when the server fell back to plain synthesis. */
export type TtsSpeech = {
  url: string
  speech?: string
  alignment?: { chars: string; starts: number[] } | null
  /** The url relays a STREAMED synthesis (POST /tts/stream with the server's
   *  NEO_TTS_STREAM on): sound starts before the clip is complete, there is
   *  no alignment, and the duration is unknown until it has all arrived. */
  streamed?: boolean
}
export async function ttsSpeech(text: string): Promise<TtsSpeech> {
  return request<TtsSpeech>('/tts', {
    method: 'POST',
    body: JSON.stringify({ text, as_url: true, timestamps: true }),
  })
}

/** The FIRST clip of a reading (voice design P3): POST /tts/stream, which
 *  streams when the server has it on and otherwise answers exactly like
 *  ttsSpeech. A server without the route (404/405) falls back to ttsSpeech. */
export async function ttsSpeechFirst(text: string): Promise<TtsSpeech> {
  try {
    return await request<TtsSpeech>('/tts/stream', {
      method: 'POST',
      body: JSON.stringify({ text }),
    })
  } catch (e) {
    // Only "no such route" (a server older than the SPA) falls back; a real
    // failure (502, network) propagates so the caller's retry sees it.
    const status = (e as { status?: number } | null)?.status
    if (status === 404 || status === 405) return ttsSpeech(text)
    throw e
  }
}

/* ---------------------------------------------------------------------- *
 * Calls — the web-app-originated voice transport (one thread, many          *
 * transports, phase 1). A call drives an ORDINARY web task: these endpoints  *
 * open/close the envelope and record latency; the turns themselves go in     *
 * through the normal composer path, which is what keeps a spoken thread      *
 * identical to a typed one. See neo/web/routes/calls.py.                      *
 * ---------------------------------------------------------------------- */

export type StartedCall = {
  call_id: string
  task_number: number
  /** True when this call created the thread (the "call Neo" button) rather
   *  than attaching to one you were already in. */
  minted: boolean
  started_at: number
}

export type CallStats = {
  turns: number
  asr_ms_median: number | null
  post_ms_median: number | null
  reply_ms_median: number | null
  reply_ms_max: number | null
}

/** Open a call. Omit `taskNumber` to have the call mint its own thread. */
export function startCall(taskNumber?: number): Promise<StartedCall> {
  return request<StartedCall>('/calls', {
    method: 'POST',
    body: JSON.stringify(taskNumber ? { task_number: taskNumber } : {}),
  })
}

/** Tell the call that a message it just sent was a SPOKEN turn.
 *
 *  The browser posts through the ordinary composer (optimistic bubble, retry,
 *  poll cursor) and then points the call at the row — rather than sending
 *  through a second path that would have to reimplement all of that, and would
 *  drift from the typed one. `/calls/{id}/turn` also accepts a raw `body` for
 *  transports with no composer of their own (the phone, phase 2).
 *
 *  Resolves with the turn id to report reply latency against. */
export function recordCallTurn(
  callId: string,
  messageId: number,
  meta?: { asrMs?: number },
): Promise<{ ok: boolean; turn_id: number; user_message_id: number }> {
  return request(`/calls/${encodeURIComponent(callId)}/turn`, {
    method: 'POST',
    body: JSON.stringify({
      message_id: messageId,
      ...(meta?.asrMs != null ? { asr_ms: meta.asrMs } : {}),
    }),
  })
}

/** How long the caller actually waited to hear that turn's answer. Pure
 *  instrumentation — fire and forget, never block the conversation on it. */
export function reportCallReply(callId: string, turnId: number, replyMs: number): void {
  void request(`/calls/${encodeURIComponent(callId)}/turn/${turnId}/reply`, {
    method: 'POST',
    body: JSON.stringify({ reply_ms: replyMs }),
  }).catch(() => {})
}

/** Hang up. Idempotent server-side: ending twice writes one summary row. */
export function endCall(
  callId: string,
  reason = 'hangup',
): Promise<{ ok: boolean; duration_secs?: number; stats?: CallStats }> {
  return request(`/calls/${encodeURIComponent(callId)}/end`, {
    method: 'POST',
    body: JSON.stringify({ reason }),
  })
}

export function getSettings(
  signal?: AbortSignal,
): Promise<{
  settings: UserSettings
  /** Whether this person has a Claude seat connected — never the token. */
  seat: SeatStatus
  valid_channels: string[]
  contacts_app_options: string[]
  /** Selectable models, same list as the per-thread picker. */
  model_options: ModelOption[]
  // Whether this viewer may turn on auto_ship_own_promotions (super admin on
  // an instance that allows Neo mods). The toggle renders only when true.
  can_auto_ship?: boolean
}> {
  return request('/settings', { signal })
}

export function updateSettings(
  // acknowledge_risks rides along ONLY when enabling hands-free: the server
  // refuses selfdrive_full_enabled: true without it (error "ack_required").
  patch: Partial<UserSettings> & { acknowledge_risks?: boolean },
): Promise<{ ok: boolean; settings: UserSettings }> {
  return request('/settings', { method: 'PATCH', body: JSON.stringify(patch) })
}

/* -------------------------------- Contacts ------------------------------- */

/** A federated contact suggestion from GET /api/contacts. `source` is the
 *  integration slug the row came from (e.g. 'ms_graph', 'slack'). */
export type Contact = { name: string; email: string; source: string }

/** Typeahead against the federated contacts endpoint. The server never fans
 *  out for queries under 2 chars and returns at most 8 deduped results. Pass an
 *  AbortSignal so the caller can cancel a superseded keystroke. */
export function searchContacts(
  q: string,
  signal?: AbortSignal,
): Promise<{ contacts: Contact[] }> {
  return request(`/contacts?q=${encodeURIComponent(q)}`, { signal })
}

/* ------------------------------- Integrations ------------------------------ */

export type IntegrationStatus = 'connected' | 'expired' | 'disconnected' | string

/**
 * One integration row as projected by `integrations_registry.status_for`.
 * Never carries the token/api-key value. `status` is the internal label —
 * `expired` is surfaced to the user as "needs refresh".
 */
export type IntegrationRow = {
  slug: string
  display_name: string
  kind: string // 'oauth' | 'api_key' | ...
  status: IntegrationStatus
  identity?: string | null
  expires_at?: number | null // epoch seconds
  issued_at?: number | null // epoch seconds
  scopes: string[]
  flag_present: boolean
  flag_required: boolean
  token_present: boolean
  has_refresh_token: boolean
  last_refresh_error?: string | null
  actions: string[]
  start_route?: string | null
  mailbox_status?: string | null
  note?: string | null
  /** What Disconnect will do, shown before it does it. */
  disconnect_note?: string | null
  /** false only for an oauth row whose org-level client config was never
   * saved — Connect would 503 into an admin-only setup page, so the UI
   * treats it as not-yet-connectable rather than a real affordance. */
  oauth_client_configured?: boolean
  /** Self-onboarding help for api_key connectors: how to get the key + link. */
  key_help?: string | null
  key_url?: string | null
  /** The service runs at the customer's own address: ask for it with the key. */
  needs_address?: boolean
  address?: string | null
  /** What the key is for; sent back with it, so an open form can't outlive a change. */
  key_for?: string | null
  // augmented by list_groups for the grouped view:
  category?: string
  icon?: string
  /** Logo from the federated pipeline. A bundled brand svg (AppLogo) wins
   *  over it: the pipeline returns wordmarks for some brands (Microsoft,
   *  HubSpot) that read as blank on a tile. */
  icon_url?: string | null
  /** Plain https URL "This device" opens (the site, never an internal route). */
  open_url?: string | null
  /** Streamed-browser platform for "On Neo" / "On <device>"; null = not a
   *  browser-session connection. */
  browser_platform?: string | null
  /** A Neo sign-in token that grants no data (openid/email/profile only). */
  signed_in_only?: boolean
  /** Overrides the status pill's label (e.g. "Signed in only"). */
  status_label?: string | null
  /** The one action that fixes a signed-in-only row ("Connect Gmail"). */
  connect_action?: { label: string; href: string } | null
  /** Refresh health, NOT access-token expiry. */
  refresh_health?: RefreshHealth | null
  refresh_label?: string | null
  can_read_mail?: boolean
  /** One entry per connected address of a multi-account row. */
  accounts?: ConnectedAccount[]
  /** The app detail page's connection panel. */
  connection?: ConnectionDetail
}

export type RefreshHealth = 'ok' | 'failing' | 'no_refresh_token'

export type ConnectedAccount = {
  account: string | null
  address?: string | null
  is_default: boolean
  scopes: string[]
  can_read_mail: boolean
  refresh_health?: RefreshHealth | null
  refresh_label?: string
  last_refresh_error?: string | null
}

export type ConnectionDetail = {
  account?: string | null
  refresh_health?: RefreshHealth | null
  refresh_label?: string | null
  signed_in_only: boolean
  can_read_mail: boolean
  granted_scopes: string[]
  required_scopes: string[]
  missing_scopes: string[]
  accounts: ConnectedAccount[]
  actions: {
    reauthorize?: string
    grant_more?: string
    switch_account?: string
    add_account?: string
    connect?: string
    connect_gmail?: string
  }
}

/** A category bucket of integration rows + per-bucket counts. */
export type IntegrationGroup = {
  title: string
  rows: IntegrationRow[]
  total: number
  connected: number
  needs_refresh: number
  disconnected: number
}

/** Global counts across all integration rows. */
export type IntegrationSummary = {
  total: number
  connected: number
  needs_refresh: number
  disconnected: number
}

/** Shape of GET /api/integrations (mirrors `integrations_registry.list_groups`). */
/** One catalog APP (generic product) with its connected account instances.
 *  The registry's flat connection rows fold into these server-side — e.g.
 *  several Google accounts are ONE app with multiple connections. */
export type CatalogApp = {
  id: string
  name: string
  /** Generic what-is-this copy (user-agnostic; personal notes live on rows). */
  description: string
  icon: string
  multi_account: boolean
  /** Built in, but nobody has tried it with a real account yet. */
  not_yet_tested?: boolean
  connections: IntegrationRow[]
  connected: number
  /** Folded on by connect_flow.attach — every way into this app, ranked. */
  methods?: ConnectMethod[]
  chosen?: ConnectMethod | null
  status?: AppStatus
  status_label?: string
  blocked_by?: string | null
}

/** A catalog app the user hasn't connected yet (the browse/add list). */
export type CatalogAvailable = Omit<CatalogApp, 'connections' | 'connected'>

/* ------------------------- Connect: the method ladder ----------------------
 * An app has SEVERAL ways in, ranked, each with its own status. The fourth
 * status — `unavailable`, with a reason and who can fix it — is what turns a
 * dead Connect button into a visible fork.
 */

export type MethodType = 'oauth' | 'service_account' | 'api_key' | 'browser'
export type MethodStatus = 'connected' | 'expired' | 'available' | 'unavailable'

export type ConnectMethod = {
  type: MethodType
  slug: string
  label: string
  detail: string
  status: MethodStatus
  rank: number
  /** Why it's unavailable, in the user's words. */
  reason?: string | null
  /** 'super_admin' | 'you' — who can unblock it. */
  who_can_fix?: string | null
  start_route?: string | null
  account?: string | null
  runtime?: string | null
  /** api_key methods: where the user goes to get the key. */
  key_help?: string | null
  key_url?: string | null
  needs_address?: boolean
  address?: string | null
  /** What the key is for; sent back with it, so an open form can't outlive a change. */
  key_for?: string | null
}

/** An app's own status, derived from its best method. */
export type AppStatus = 'connected' | 'expired' | 'ready' | 'needs_setup' | 'unavailable'

export type Ladder = {
  app_id: string
  methods: ConnectMethod[]
  chosen: ConnectMethod | null
  status: AppStatus
  status_label: string
  blocked_by?: string | null
}

/** The half of an app an admin sets up once for the whole org. */
export type OrgSetup = {
  slug: string
  state: 'removed' | 'needs_setup' | 'ready'
  missing: string[]
  can_manage: boolean
  /** Names of the people who can do it. */
  can_set_up: string[]
  /** Set when the setup lives on a Settings page instead of this screen. */
  settings?: string
}

export type ConnectDescribe = Ladder & {
  app: { id: string; name: string; description: string; icon: string; multi_account: boolean }
  capabilities: string[]
  /** Set when a connection PROVIDER (Microsoft 365, Google, Slack) owns this
   *  app; null for everything else. */
  provider?: string | null
  /** False = the org admin has not set the provider's sign-in up yet, so the
   *  sheet offers "Ask my admin" instead of a sign-in button. */
  provider_ready?: boolean
  /** One plain-language line per permission THIS connect asks for. Empty for
   *  apps no provider owns; the sheet falls back to `capabilities`. */
  access?: AccessLine[]
  org_setup?: OrgSetup | null
}

export type AccessLine = {
  sentence: string
  group: string
  writes: boolean
  sensitive: boolean
}

/** One tile on the connect sheet's Pick screen. */
export type ConnectTile = {
  /** Built in, but nobody has tried it with a real account yet. */
  not_yet_tested?: boolean
  id: string
  name: string
  description: string
  icon: string
  connected: boolean
  accounts: number
  /** WHICH account(s) are connected, e.g. the email. */
  account_labels?: string[]
}

export function connectCatalog(q = '', signal?: AbortSignal): Promise<{ apps: ConnectTile[]; total: number }> {
  const qs = q.trim() ? `?q=${encodeURIComponent(q.trim())}` : ''
  return request(`/connect/catalog${qs}`, { signal })
}

// --- Org admin: set up a provider's sign-in app once (super admin only) ---

export type ProviderSummary = {
  id: string
  display: string
  auth_kind: string
  configured: boolean
  ready: boolean
  source: 'settings' | 'env' | 'file' | 'none' | string
}

export type ProviderField = {
  key: string
  label: string
  secret: boolean
  required: boolean
  default: string
  help: string
  /** Always '' for the secret: the server never sends it back. */
  value: string
  is_set: boolean
}

export type ProviderSetup = ProviderSummary & {
  client_id: string
  tenant: string
  has_secret: boolean
  redirect_uri: string
  console_url: string
  setup_steps: string[]
  fields: ProviderField[]
  permissions: { id: string; sentence: string }[]
}

export function listConnectProviders(signal?: AbortSignal): Promise<{ providers: ProviderSummary[] }> {
  return request('/org/connect-providers', { signal })
}

export function getConnectProvider(id: string, signal?: AbortSignal): Promise<ProviderSetup> {
  return request(`/org/connect-providers/${encodeURIComponent(id)}`, { signal })
}

/** `secret` is sent only when the admin typed one; leaving it out keeps the
 *  stored secret. */
export function saveConnectProvider(
  id: string,
  body: { values: Record<string, string>; secret?: string },
): Promise<ProviderSetup> {
  return request(`/org/connect-providers/${encodeURIComponent(id)}`, {
    method: 'PUT',
    body: JSON.stringify(body),
  })
}

/** The connect state machine:
 *  picking_method → gathering → launching → needs_human(sign_in|2fa|captcha|sso)
 *  → verifying → connected | failed  */
export type ConnectState =
  | 'picking_method' | 'gathering' | 'launching'
  | 'needs_human' | 'verifying' | 'connected' | 'failed'

export type ConnectSession = {
  session_id: string
  app_id: string
  app_name: string
  state: ConnectState
  reason?: string | null
  message?: string | null
  method: ConnectMethod | null
  runtime: string
  stream_url?: string | null
  redirect_url?: string | null
  account?: string | null
  ladder: ConnectMethod[]
  next_method: ConnectMethod | null
  terminal: boolean
  events: { state: string; reason?: string | null; message?: string | null; at: number }[]
  updated: number
  error?: string
}

export function describeConnect(appId: string, signal?: AbortSignal): Promise<ConnectDescribe> {
  return request(`/connect/${encodeURIComponent(appId)}`, { signal })
}

export function startConnect(
  appId: string,
  body: { method?: MethodType; runtime?: string } = {},
): Promise<ConnectSession> {
  return request(`/connect/${encodeURIComponent(appId)}/session`, {
    method: 'POST',
    body: JSON.stringify(body),
  })
}

export function pollConnect(sid: string, signal?: AbortSignal): Promise<ConnectSession> {
  return request(`/connect/sessions/${encodeURIComponent(sid)}`, { signal })
}

export function advanceConnect(sid: string, runtime?: string): Promise<ConnectSession> {
  return request(`/connect/sessions/${encodeURIComponent(sid)}/advance`, {
    method: 'POST',
    body: JSON.stringify(runtime ? { runtime } : {}),
  })
}

export function fallbackConnect(sid: string): Promise<ConnectSession> {
  return request(`/connect/sessions/${encodeURIComponent(sid)}/fallback`, { method: 'POST' })
}

/** Probe, don't assume: a closed window is not evidence a token landed. */
export function verifyConnect(sid: string): Promise<ConnectSession> {
  return request(`/connect/sessions/${encodeURIComponent(sid)}/verify`, { method: 'POST' })
}

export function cancelConnect(sid: string): Promise<{ ok?: boolean }> {
  return request(`/connect/sessions/${encodeURIComponent(sid)}/cancel`, { method: 'POST' })
}

export type AccessRequestResult = {
  ok?: boolean
  request_id?: string
  approvers?: { email: string; name: string }[]
  summary?: string
  error?: string
}

/** When every method is blocked: file the ask with whoever can unblock it. */
export function requestConnectAccess(appId: string): Promise<AccessRequestResult> {
  return request(`/connect/${encodeURIComponent(appId)}/request-access`, { method: 'POST' })
}

export type IntegrationsPayload = {
  rows: IntegrationRow[]
  /** slug -> default browser runtime ("auto" when unset) */
  runtime?: Record<string, string>
  /** slug -> who may use the shared sign-in ("approve" when unset) */
  sharing?: Record<string, string>
  /** slug -> what the viewer can do about it; absent = show nothing */
  sharing_access?: Record<string, SharingAccess>
  groups: IntegrationGroup[]
  summary: IntegrationSummary
  catalog?: { apps: CatalogApp[]; available: CatalogAvailable[] }
  error?: string
}

export function getIntegrations(signal?: AbortSignal): Promise<IntegrationsPayload> {
  return request('/integrations', { signal })
}

export type IntegrationActionResult = {
  ok?: boolean
  slug?: string
  message?: string
  /** 'err' = done here, but the service did not confirm its half. */
  level?: 'ok' | 'err'
  /** Where the person finishes it by hand. */
  link?: string | null
  error?: string
}

/** Refresh a connection's OAuth token (scoped to the signed-in user). */
export function refreshIntegration(slug: string): Promise<IntegrationActionResult> {
  return request(`/integrations/${encodeURIComponent(slug)}/refresh`, { method: 'POST' })
}

/** Disconnect a connection (and end its access at the service, where it can). */
export function disconnectIntegration(slug: string, account?: string | null): Promise<IntegrationActionResult> {
  const q = account ? `?account=${encodeURIComponent(account)}` : ''
  return request(`/integrations/${encodeURIComponent(slug)}/disconnect${q}`, { method: 'POST' })
}

/** Rotate an api-key integration's secret (scoped to the signed-in user). */
export function rotateApiKey(
  slug: string,
  apiKey: string,
  address?: string,
  keyFor?: string | null,
): Promise<IntegrationActionResult> {
  return request(`/integrations/${encodeURIComponent(slug)}/key`, {
    method: 'POST',
    body: JSON.stringify({
      api_key: apiKey, ...(address ? { address } : {}), ...(keyFor ? { key_for: keyFor } : {}),
    }),
  })
}

/** Pause an integration (removes its enable flag; does not touch the token). */
export function pauseIntegration(slug: string): Promise<IntegrationActionResult> {
  return request(`/integrations/${encodeURIComponent(slug)}/pause`, { method: 'POST' })
}

/** Re-enable a paused integration. */
export function enableIntegration(slug: string): Promise<IntegrationActionResult> {
  return request(`/integrations/${encodeURIComponent(slug)}/enable`, { method: 'POST' })
}

/* ----------------------------------- Files --------------------------------- */

/** One unified Files row as projected by `neo_aggregator.unified_files`. */
export type FileRow = {
  source: string // 'drive' | 'sharepoint' | 'onedrive' | 'notion'
  name: string
  url: string
  folder: string
  modified: string // humanized / ISO display string ('' when unknown)
  modified_raw: number // epoch seconds (0 when unknown)
}

/** Shape of GET /api/files (mirrors the Jinja /files view). */
export type FilesPayload = {
  files: FileRow[]
  errors: SourceErrors // per-source key → sanitized message
  source: string // the active source chip ('all' | a single source)
}

export function getFiles(
  source?: string,
  signal?: AbortSignal,
): Promise<FilesPayload> {
  const qs = source ? `?source=${encodeURIComponent(source)}` : ''
  return request(`/files${qs}`, { signal })
}

/** The hands-free fast lane (neo/web/routes/handsfree_intent): is this
 *  utterance a jump, and to which of MY threads? */
export type HandsFreeIntent = {
  intent: 'goto' | 'back' | 'none'
  task?: number
  title?: string
  candidates?: { task: number; title: string }[]
  confidence: number
  ms?: number
}

export function postHandsFreeIntent(text: string, task: number, signal?: AbortSignal): Promise<HandsFreeIntent> {
  return request('/handsfree/intent', { method: 'POST', body: JSON.stringify({ text, task }), signal })
}

export function getTasks(
  signal?: AbortSignal,
  view?: ThreadLifecycle,
): Promise<{ tasks: TaskSummary[]; view?: string; purge_after_days?: number }> {
  const qs = view && view !== 'active' ? `?view=${view}` : ''
  return request<{ tasks: TaskSummary[]; view?: string; purge_after_days?: number }>(
    `/tasks${qs}`,
    { signal },
  ).then(r => {
    // Bounds the #NNNN jump cards (knownTasks.ts): a number far past every
    // task this viewer has been shown is never fetched.
    if (Array.isArray(r?.tasks)) noteTasks(r.tasks.map(t => t?.task_number))
    return r
  })
}

/* ---------------------------------- Push ---------------------------------- */

/** Server's Web Push config. `enabled:false` when the backend has no VAPID
 *  keys / pywebpush — the UI hides the "turn on notifications" affordance. */
export type PushPubKey = { enabled: boolean; publicKey?: string }

export function getPushPubKey(signal?: AbortSignal): Promise<PushPubKey> {
  return request('/push/pubkey', { signal })
}

/** Persist a browser PushSubscription (its .toJSON() shape) for the session
 *  user. Best-effort — a failure here never blocks the app. */
export function subscribePush(subscription: unknown): Promise<{ ok: boolean }> {
  return request('/push/subscribe', {
    method: 'POST',
    body: JSON.stringify(subscription),
  })
}

/** Send ONE test notification to the signed-in user's own subscriptions
 *  (the setup card's "Send test notification"). On macOS Chrome can report
 *  permission "granted" while System Settings → Notifications blocks it, so
 *  sending one is the only honest check. 429 when clicked too fast. */
export function sendTestPush(): Promise<{ ok: boolean; enabled?: boolean; sent?: number; error?: string }> {
  return request('/push/test', { method: 'POST' })
}

/** Start a new web conversation; returns its task number. */
export function createTask(signal?: AbortSignal): Promise<{ task_number: number }> {
  return request('/tasks', { method: 'POST', signal })
}

/** Human-edit the task's one-line summary (locks it from AI overwrite). */
export function updateTaskSummary(
  taskNumber: number | string,
  summary: string,
): Promise<{ ok: boolean; summary: string }> {
  return request(`/tasks/${taskNumber}/summary`, {
    method: 'PATCH',
    body: JSON.stringify({ summary }),
  })
}

/** Human rename of the thread title. Locks it against the auto-namer. */
export type ModelOption = {
  id: string; label: string; sub?: string; provider?: string
  /** An older model: pickers fold it under "More models". */
  legacy?: boolean
  /** On the "" (default) row only: the model id it runs right now. */
  resolves_to?: string
}

/** Selectable models for the per-task picker. */
export function getModels(): Promise<{ models: ModelOption[]; labels?: Record<string, string> }> {
  return request('/models')
}

/** Pin (or clear, model="") the task's model override. */
export function setTaskModel(
  taskNumber: number, model: string,
): Promise<{ ok: boolean; model: string }> {
  return request(`/tasks/${taskNumber}/model`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ model }),
  })
}

/** Per-thread runtime override — testing only. "" = Neo's loop (default),
 *  "claude_code" = the old harness for this one thread. */
export function setTaskRuntime(
  taskNumber: number, runtime: string,
): Promise<{ ok: boolean; runtime: string }> {
  return request(`/tasks/${taskNumber}/runtime`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ runtime }),
  })
}

/** Star or unstar a task. Starred tasks pin to the top of the task list. */
export function setTaskStarred(
  taskNumber: number, starred: boolean,
): Promise<{ ok: boolean; starred: boolean }> {
  return request(`/tasks/${taskNumber}/star`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ starred }),
  })
}

/** The posture presets. "custom" means the person writes the prompt. */
export type AutopilotPersona =
  'steady' | 'assertive' | 'cautious' | 'bold' | 'terse' | 'custom'

/** Everything the wheel's settings panel can write. All optional: a POST
 *  carrying none of these is the plain arm/disarm call it always was. */
export interface AutopilotSettings {
  minutes: number
  max_streak: number
  /** Drive only while this person's own Anthropic SEAT is paying, never the
   *  org API key. Not presence — see spawn_options.seat_gate_state. */
  on_seat: boolean
  /** Come back by itself when the seat's cooldown ends. */
  resume: boolean
  persona: AutopilotPersona
  prompt: string
  prompt_edited: boolean
  /** Full Autopilot ("auto") only: approve this thread's own selfmod cards
   *  without a tap. Default off; the server refuses turning it on unless
   *  the caller is a super admin on their own thread. */
  auto_commit: boolean
}

/** Arm or disarm the thread's steering wheel. ``minutes`` is the re-check
 *  cadence (default 2); omit it to keep the thread's current cadence.
 *  ``mode`` is "drafts" (default) or "auto" (Full Autopilot) — owner-only.
 *  Neither mode ever sends a message suggestion on its own; "auto" only
 *  additionally makes ``auto_commit`` eligible. ``settings`` carries the
 *  panel's fields; the server clamps them and refuses on_seat when no
 *  Claude seat is billing this person's turns (error "no_seat_connected"),
 *  and refuses auto_commit for anyone but a super admin. */
export function setSelfDriving(
  taskNumber: number, enabled: boolean, minutes?: number,
  mode?: 'drafts' | 'auto', settings?: Partial<AutopilotSettings>,
): Promise<{ ok: boolean; self_driving: boolean; mode?: 'drafts' | 'auto' | null; minutes: number }> {
  const body: Record<string, unknown> = { enabled }
  if (minutes !== undefined) body.minutes = minutes
  if (mode !== undefined) body.mode = mode
  for (const [k, v] of Object.entries(settings ?? {})) {
    if (v !== undefined) body[k] = v
  }
  return request(`/tasks/${taskNumber}/self-driving`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
}

/** Auto-generate the posture prompt for a thread. Returns a SUGGESTION —
 *  nothing is saved until the panel's own save call. */
export function generateAutopilotPrompt(
  taskNumber: number, persona: AutopilotPersona,
): Promise<{ ok: boolean; persona: AutopilotPersona; prompt: string }> {
  return request(`/tasks/${taskNumber}/self-driving/prompt`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ persona }),
  })
}

export function renameTaskTitle(
  taskNumber: number | string,
  title: string,
): Promise<{ ok: boolean; title: string; title_locked: boolean }> {
  return request(`/tasks/${taskNumber}/title`, {
    method: 'PATCH',
    body: JSON.stringify({ title }),
  })
}

export type MeetingAttendee = { name: string; email: string; response: string }
export type Meeting = {
  id: string
  title: string
  /** epoch ms */
  start: number | null
  end: number | null
  organizer?: string | null
  attendees: MeetingAttendee[]
  join_url?: string | null
  notes?: string | null
  location?: string | null
  web_link?: string | null
  /** Meeting-prep thread, when the calendar scan created one. */
  task_number?: number | null
  /** RSVP: the Graph event id actions run against; my current response
   *  (none|accepted|tentativelyAccepted|declined|organizer); organizer
   *  events can't be RSVP'd. */
  event_id?: string | null
  my_response?: string
  is_organizer?: boolean
}

export function respondToMeeting(
  eventId: string,
  response: 'accept' | 'tentative' | 'decline',
): Promise<{ ok: boolean }> {
  return request('/meetings/respond', {
    method: 'POST',
    body: JSON.stringify({ event_id: eventId, response }),
  })
}

/** Today's calendar with full detail — drives the Home meetings widget. */
export function getMeetings(signal?: AbortSignal): Promise<{ meetings: Meeting[] }> {
  return request('/meetings', { signal })
}

export type InboxMessage = {
  id: string
  subject: string
  from_name: string
  from_email: string
  /** ISO 8601 UTC from Graph, e.g. "2026-08-07T18:22:05Z" */
  received: string | null
  unread: boolean
  preview: string
  web_link?: string | null
}

/** The signed-in user's own inbox (per-user Graph token; never someone
 *  else's mailbox). connected=false → they haven't linked Microsoft 365. */
export function getInbox(
  signal?: AbortSignal,
): Promise<{ connected: boolean; messages: InboxMessage[] }> {
  return request('/inbox', { signal })
}

export type InboxMessageFull = InboxMessage & {
  body_text: string
  to: (string | null)[]
  cc: (string | null)[]
}

/** One full message (body included) from the viewer's own mailbox. */
export function getInboxMessage(
  id: string,
  signal?: AbortSignal,
): Promise<InboxMessageFull> {
  return request(`/inbox/${encodeURIComponent(id)}`, { signal })
}

/** Move a message in the viewer's own mailbox to its Archive folder. */
/** Archive returns the message's NEW id (Graph move re-ids it) for Undo. */
export function archiveInboxMessage(id: string): Promise<{ ok: boolean; new_id?: string | null }> {
  return request(`/inbox/${encodeURIComponent(id)}/archive`, { method: 'POST' })
}

/** Undo an archive: move the message (post-move id) back to the Inbox. */
export function unarchiveInboxMessage(id: string): Promise<{ ok: boolean; new_id?: string | null }> {
  return request(`/inbox/${encodeURIComponent(id)}/unarchive`, { method: 'POST' })
}

/* ------------------------------ Home snapshot ------------------------------ */

/** Per-source health.
 *
 *  `ok: false` means we could not find out — that panel's numbers are
 *  PLACEHOLDERS, not counts. Before this envelope a timed-out source returned
 *  a plain `0`, indistinguishable from a genuinely empty queue, so the UI
 *  showed a confident zero for "we have no idea".
 *
 *  `stale_secs` is the age of the data being served, or null when nothing
 *  real is being served at all (null, not 0 — 0 would read as "fresh"). */
export type SourceHealth = {
  ok: boolean
  stale_secs: number | null
  error: string | null
}

export type SourceEnvelope<T> = SourceHealth & { data: T }

/** Every Home panel in ONE response, each in its own health envelope.
 *
 *  Home renders its panels from independent fetches that never met, so a
 *  cross-source observation had nowhere it could be computed. This is that
 *  meeting point. */
export type HomeSnapshot = {
  generated_at: number
  sources: {
    home: SourceEnvelope<HomeSummary>
    meetings: SourceEnvelope<{ meetings: Meeting[] }>
    triage: SourceEnvelope<TriagePayload>
    inbox: SourceEnvelope<{ connected: boolean; messages: InboxMessage[] }>
  }
  /** Which panels are NOT telling the truth right now — a one-glance read for
   *  a degraded banner, so each widget does not have to work it out alone. */
  degraded: HomeSnapshotSource[]
}

export type HomeSnapshotSource =
  | 'home' | 'meetings' | 'triage' | 'inbox'

/** Fetch the whole dashboard at once; pass `sources` for a subset.
 *
 *  This is not a staler read than the individual endpoints it composes: the
 *  server adds NO cache of its own, so every source still consults its own
 *  warm cache at its own TTL (meetings 120s, inbox 60s). */
export function getHomeSnapshot(
  signal?: AbortSignal,
  opts?: { sources?: HomeSnapshotSource[] },
): Promise<HomeSnapshot> {
  const only = opts?.sources?.length ? `?sources=${opts.sources.join(',')}` : ''
  return sharedGet(`/home/snapshot${only}`, signal)
}

/** A paired Neo desktop client (the browser bridge) as /api/desktop/status
 *  reports it. Owner-scoped server-side: this list is only ever the devices
 *  the signed-in person owns or was granted, never the whole fleet. */
export type DesktopDevice = {
  label: string
  device_id?: string | null
  owner?: string | null
  owned?: boolean
  paired_at?: string | null
  online?: boolean
  bridge_ready?: boolean
  bridge_running?: boolean | null
  bridge_error?: string | null
  /** Tunnel advertised without a CDP gate token (desktop app older than 0.8.0). */
  bridge_insecure?: boolean
  /** The desktop app's iMessage relay (macOS). Undefined = the app predates
   *  reporting it, which is NOT the same as the relay being off. */
  imessage?: {
    running?: boolean
    supported?: boolean
    lastError?: string | null
    lastSyncAt?: number | null
  } | null
  seconds_ago?: number | null
  version?: string | null
  platform?: string | null
  arch?: string | null
  latest_version?: string | null
  update_available?: boolean
}

/** My paired desktops, with live heartbeat/bridge state. */
export function getDesktopStatus(
  signal?: AbortSignal,
): Promise<{ ok?: boolean; devices?: DesktopDevice[] }> {
  return request('/desktop/status', { signal })
}

/** Semantic search over tasks — returns task_numbers ranked by relevance. */
export function searchTasks(
  q: string,
  signal?: AbortSignal,
  fast = false,
): Promise<{ task_numbers: number[]; ranked?: boolean }> {
  // fast=true: the server's retrieval preview (no model, ~0.3s) unless a
  // ranked answer is cached (ranked: true). The plain call is the ranked,
  // final answer.
  return request(`/tasks/search?q=${encodeURIComponent(q)}${fast ? '&fast=1' : ''}`, { signal })
}

/** Schedule a draft card's send for a future time (epoch seconds). Fires via the
 *  same send path a manual Send uses. A card edited before then does not go:
 *  the schedule is canceled and the person schedules it again.
 *  `snapshot` is what the card displayed at the tap, as for sendDraft. */
export function scheduleDraft(
  taskNumber: number | string,
  draftId: string,
  sendAt: number,
  snapshot?: DraftSendSnapshot,
): Promise<{ ok: boolean; scheduled_at: number }> {
  return request(`/tasks/${taskNumber}/drafts/${encodeURIComponent(draftId)}/schedule`, {
    method: 'POST',
    body: JSON.stringify({ send_at: sendAt, ...tapBody(snapshot) }),
  })
}

/** Cancel a scheduled send (the draft stays; it just won't auto-fire). */
export function cancelScheduledDraft(
  taskNumber: number | string,
  draftId: string,
): Promise<{ ok: boolean }> {
  return request(`/tasks/${taskNumber}/drafts/${encodeURIComponent(draftId)}/schedule`, {
    method: 'DELETE',
  })
}

/** Move a thread to the Deleted bin. Stops the work found in its folder,
 *  cancels its reminders and scheduled sends, and disarms self-driving. Work
 *  that left the folder is not found; posts already queued in another service
 *  stay queued (see lifecycleNote). Restorable for `purge_after_days`
 *  from the Deleted tab, then hard-deleted automatically. */
export function deleteTask(
  taskNumber: number | string,
): Promise<{ ok: boolean; task_number: number; purge_after_days?: number }> {
  return request(`/tasks/${taskNumber}`, { method: 'DELETE' })
}

/** What to tell the person after a lifecycle call: work that may still run, and
 *  posts another service will still send. "" = nothing to say. */
export function lifecycleNote(result: unknown): string {
  if (result instanceof ApiError) return result.code === 'still_running' ? result.message : ''
  const r = result as {
    stopped?: { not_stopped?: string; still_queued?: string }
    purged?: { still_queued?: string }
    not_stopped?: Record<string, string>
    still_queued?: Record<string, string>
    failed?: Record<string, string>
  } | null | undefined
  const one = [r?.stopped?.not_stopped, r?.stopped?.still_queued, r?.purged?.still_queued]
    .filter(Boolean)
  if (one.length) return one.join('\n\n')
  const kept = Object.entries(r?.failed ?? {}).filter(([, why]) => why.includes('still be running'))
  const said = [
    ...Object.entries(r?.not_stopped ?? {}), ...kept, ...Object.entries(r?.still_queued ?? {})]
  return said.map(([n, why]) => `#${n}: ${why}`).join('\n')
}

/** Archive a thread: stops the same things as delete, but kept forever and never
 *  auto-purged. */
export function archiveTask(
  taskNumber: number | string,
): Promise<{ ok: boolean; task_number: number }> {
  return request(`/tasks/${taskNumber}/archive`, { method: 'POST' })
}

/** Bring a thread back to the live list from either bin. Restores the
 *  thread, not the work: nothing restarts until you send a message. */
export function restoreTask(
  taskNumber: number | string,
): Promise<{ ok: boolean; task_number: number }> {
  return request(`/tasks/${taskNumber}/restore`, { method: 'POST' })
}

/** HARD delete — the thread, its messages and its workspace, permanently.
 *  There is no undo; always confirm before calling this. */
export function purgeTask(
  taskNumber: number | string,
): Promise<{ ok: boolean; task_number: number }> {
  return request(`/tasks/${taskNumber}/purge`, { method: 'POST' })
}

/** One lifecycle action over a multi-selection, or over a whole bin when
 *  `scope` is given (the "empty the bin" button). */
export function bulkLifecycle(
  action: LifecycleAction,
  opts: { taskNumbers?: number[]; scope?: 'archived' | 'deleted' },
): Promise<{ action: string; ok: number[]; failed: Record<string, string> }> {
  return request('/tasks/lifecycle', {
    method: 'POST',
    body: JSON.stringify(
      opts.scope
        ? { action, scope: opts.scope }
        : { action, task_numbers: opts.taskNumbers ?? [] },
    ),
  })
}

/** Toggle a skill on/off for the signed-in user. `disabled=true` drops the
 *  skill from Neo's spawn prompt; false restores it. */
export function toggleSkill(
  name: string,
  disabled: boolean,
): Promise<{ ok: boolean; name: string; disabled: boolean }> {
  return request(`/skills/${encodeURIComponent(name)}/toggle`, {
    method: 'POST',
    body: JSON.stringify({ disabled }),
  })
}

/** Edit a skill's rule text (and optionally its title) in place. Writes the
 *  markdown file behind the skill; frontmatter (priority, surfaces) survives. */
export function updateSkill(
  name: string,
  patch: { body?: string; title?: string },
): Promise<{ ok: boolean; name: string }> {
  return request(`/skills/${encodeURIComponent(name)}`, {
    method: 'PATCH',
    body: JSON.stringify(patch),
  })
}

export function getSkills(
  signal?: AbortSignal,
): Promise<{ skills: Skill[]; user: string | null }> {
  return request('/skills', { signal })
}

export function getTask(
  taskNumber: number | string,
  signal?: AbortSignal,
  /** Newest-N tail: a 300-message thread must not ship (or render) in full on
   *  open. 0/undefined = whole thread (legacy callers). */
  tail?: number,
): Promise<TaskDetail> {
  const q = tail ? `?tail=${tail}` : ''
  return request(`/tasks/${taskNumber}${q}`, { signal })
}

/** Older page for scroll-back: newest `limit` messages strictly OLDER than
 *  `before`, ascending, + has_more_before. */
export function getMessagesBefore(
  taskNumber: number | string,
  before: number | string,
  limit = 60,
  signal?: AbortSignal,
): Promise<{ messages: Msg[]; has_more_before: boolean }> {
  return request(
    `/tasks/${taskNumber}/messages?before=${encodeURIComponent(String(before))}&limit=${limit}`,
    { signal },
  )
}

/** Lightweight reference-card metadata for a task (icon/title/subtitle/count),
 *  for rendering a jump card when one thread references another. */
export type TaskCard = {
  task_number: number
  title: string | null
  subtitle: string | null
  icon_url: string | null
  status: string | null
  msg_count: number | null
}

export function getTaskCard(
  taskNumber: number | string,
  signal?: AbortSignal,
): Promise<TaskCard> {
  return request(`/tasks/${taskNumber}/card`, { signal })
}

export function getMessagesSince(
  taskNumber: number | string,
  since: number | string,
  signal?: AbortSignal,
): Promise<MessagesPage> {
  // Never queued behind card polls, never unbounded (B): the
  // thread's own heartbeat must not wait on — or hang with — anything else.
  return request(
    `/tasks/${taskNumber}/messages?since=${encodeURIComponent(String(since))}`,
    { signal, unlimited: true, timeoutMs: GET_TIMEOUT_MS } as RequestInit,
  )
}

/** A prior task the router thinks this opening message may continue. */
export type RouteCandidate = { task_number: number; title: string }

export type PostMessageResult = {
  ok: boolean
  message_id?: number | string
  last_id?: number | string
  /** Set when the router found a strong match — the message was NOT sent yet;
   *  the UI must let the user continue the matched thread or force a new one. */
  needs_disambiguation?: boolean
  action?: 'existing' | 'ask'
  confidence?: number
  candidates?: RouteCandidate[]
  /** Neo's instant emoji ack on this message, when the rule path picked one. */
  neo_reaction?: { message_id: number; emoji: string }
  /** How many attached files the server actually stored (present only when
   *  the send carried files). Fewer than were sent means some were dropped
   *  on the way; attachments_skipped names them and why. */
  attachments_saved?: number
  attachments_skipped?: { name: string; reason: string; bytes?: number }[]
}

/** Sends must FAIL VISIBLY, never hang: on weak signal (1-bar 5G) a multi-MB upload can stall forever — fetch has no
 *  default timeout, so the optimistic bubble sat there looking sent while
 *  nothing ever reached the server. Abort after a
 *  bounded window so the composer can flip the bubble to failed + retry. */
const SEND_TIMEOUT_TEXT_MS = 30_000
const SEND_TIMEOUT_UPLOAD_MS = 120_000

/** The server answers 507 `making_room` while it clears temporary files for an
 *  upload: nothing was stored, so the same send goes again by itself. */
export const ROOM_RETRY_MS = 5_000
export const ROOM_GIVE_UP_MS = 10 * 60_000

type PostMessageOpts = {
  forceNew?: boolean; files?: File[]
  /** Called with the server's sentence each time the send waits for room. */
  onMakingRoom?: (text: string) => void
}

export async function postMessage(
  taskNumber: number | string,
  body: string,
  opts?: PostMessageOpts,
): Promise<PostMessageResult> {
  const t0 = Date.now()
  for (;;) {
    try {
      return await postOnce(taskNumber, body, opts)
    } catch (e) {
      if (!(e instanceof ApiError) || e.code !== 'making_room') throw e
      if (Date.now() - t0 >= ROOM_GIVE_UP_MS) {
        throw new Error('The server is still making room. Your message was NOT sent. Try again later.', { cause: e })
      }
      opts?.onMakingRoom?.(e.message)
      await new Promise(r => setTimeout(r, ROOM_RETRY_MS))
    }
  }
}

function postOnce(
  taskNumber: number | string,
  body: string,
  opts?: PostMessageOpts,
): Promise<PostMessageResult> {
  const hasFiles = !!(opts?.files && opts.files.length > 0)
  // Refuse an oversize file BEFORE minutes of uploading it: the limit is the
  // one this server reported on /api/me (NEO_MAX_UPLOAD_MB), never a literal.
  if (hasFiles) {
    const tooBig = oversizeUploadError(opts!.files!)
    if (tooBig) return Promise.reject(new Error(tooBig))
  }
  const ctl = new AbortController()
  const timer = setTimeout(
    () => ctl.abort(),
    hasFiles ? SEND_TIMEOUT_UPLOAD_MS : SEND_TIMEOUT_TEXT_MS,
  )
  const done = <T,>(p: Promise<T>): Promise<T> =>
    p.finally(() => clearTimeout(timer)).catch((e: unknown) => {
      if ((e as { name?: string } | null)?.name === 'AbortError') {
        throw new Error(
          hasFiles
            ? 'Upload timed out — weak connection. Your message was NOT sent.'
            : 'Send timed out — weak connection. Your message was NOT sent.',
        )
      }
      throw e
    })
  // With attachments we send multipart/form-data (files can't ride in JSON);
  // the plain-text path stays JSON so the common case is unchanged. Let the
  // browser set the multipart boundary — do NOT set Content-Type ourselves.
  if (hasFiles) {
    const fd = new FormData()
    fd.append('body', body)
    fd.append('force_new', String(opts?.forceNew ?? false))
    for (const f of opts!.files!) fd.append('files', f, f.name)
    return done(request(`/tasks/${taskNumber}/messages`, {
      method: 'POST', body: fd, signal: ctl.signal,
    }))
  }
  return done(request(`/tasks/${taskNumber}/messages`, {
    method: 'POST',
    body: JSON.stringify({ body, force_new: opts?.forceNew ?? false }),
    signal: ctl.signal,
  }))
}

/** Fields the PATCH endpoint accepts. Only provided keys are changed; the
 *  update is in-place (no new draft is created). */
export type DraftPatch = {
  /** Email drafts: the list. Slack drafts: ONE person (email) — the server
   *  clears `channel` so the person wins. */
  to?: string[] | string
  cc?: string[]
  bcc?: string[]
  subject?: string
  body?: string
  /** Email drafts: an edited RICH body. The server sanitizes it,
   *  derives the plain body from it and pushes the HTML to the provider
   *  draft. "" = switch to plain text (forget the rich body). */
  body_html?: string
  send_as?: 'echo' | 'user'
  /** Video-conferencing provider for a calendar-invite card. */
  video_provider?: 'none' | 'teams' | 'meet'
  /** Teams drafts: retarget to a different channel (display name). The
   *  backend resolves it to real ids and refreshes the thread's Teams ctx.
   *  Slack drafts: "#name" or a conversation id; the server clears `to`. */
  channel?: string
  /** Buffer drafts: the set of social channels to publish to. */
  channels?: string[]
}

/** One channel a Teams draft could post to (channel picker). */
export type TeamsChannelOption = {
  team: string
  team_id: string
  channel: string
  channel_id: string
}

/**
 * Live connection state for one integration (ConnectCard indicator + action
 * menu). `actions` is the integration's available action set (connect / refresh
 * / disconnect / pause / enable / rotate_key) — the card renders reauth/refresh/
 * disconnect from it, so which controls appear depends on the integration.
 */
export type IntegrationLiveStatus = {
  connected: boolean
  status: string
  display_name?: string | null
  kind?: string | null
  identity?: string | null
  actions?: string[]
  disconnect_note?: string | null
  has_refresh_token?: boolean
  start_route?: string | null
  last_refresh_error?: string | null
  /** The catalog app this slug folds onto. */
  app_id?: string | null
  /** Set when this method can't start: why, in the user's words. */
  blocked_reason?: string | null
  /** 'super_admin' | 'you' — who can unblock it. */
  who_can_fix?: string | null
  /** A method on the SAME app that does work, when this one is blocked. */
  alternative?: ConnectMethod | null
  /** The slug actually resolved (a "gmail" card resolves to google_personal). */
  slug?: string
  status_label?: string | null
  signed_in_only?: boolean
  connect_action?: { label: string; href: string } | null
  refresh_health?: RefreshHealth | null
  accounts?: ConnectedAccount[]
  connection?: ConnectionDetail
}

export function getIntegrationStatus(
  slug: string,
  signal?: AbortSignal,
): Promise<IntegrationLiveStatus> {
  return request(`/integrations/${encodeURIComponent(slug)}/status`, { signal })
}

/** One Slack channel a Slack draft could post to (destination picker). */
export type SlackChannelOption = {
  id: string
  /** Channel name ("qa"), or for a group DM the PEOPLE in it
   *  ("Lee Member, Sam Member") — a group DM's raw Slack name is machine
   *  junk ("mpdm-bot--alex--…-1") and must never reach the card. */
  name: string
  /** "channel" takes a leading '#'; "group_dm" is addressed by id. */
  kind?: 'channel' | 'group_dm'
  is_private: boolean
  is_member: boolean
  num_members?: number | null
}

/** Every Slack conversation Neo can post to — channels plus the group DMs
 *  it is in — channels first, alphabetical inside each. */
export function listSlackChannels(
  signal?: AbortSignal,
): Promise<{ channels: SlackChannelOption[] }> {
  return request('/slack/channels', { signal })
}

/** All channels across the user's joined teams, sorted team → channel. */
export function listTeamsChannels(
  signal?: AbortSignal,
): Promise<{ channels: TeamsChannelOption[] }> {
  return request('/teams/channels', { signal })
}

/** Canonical draft shape returned by the PATCH endpoint. */
export type CanonicalDraft = {
  draft_id: string
  to: string[]
  cc: string[]
  bcc: string[]
  subject: string
  body: string
  /** Sanitized rich body, present only while Send would send it ("" = plain). */
  body_html?: string
  send_as?: 'echo' | 'user'
}

/**
 * Edit an existing draft in place. Sends only the provided fields and returns
 * the server's canonical copy of the draft so the UI can reconcile.
 *   PATCH /api/tasks/{n}/drafts/{draft_id}  -> { ok, draft }
 */
export function updateDraft(
  taskNumber: number | string,
  draftId: string,
  patch: DraftPatch,
): Promise<{ ok: boolean; draft: CanonicalDraft }> {
  return request(`/tasks/${taskNumber}/drafts/${encodeURIComponent(draftId)}`, {
    method: 'PATCH',
    body: JSON.stringify(patch),
  })
}

/** Has this email draft been sent — including from an external mail client?
 *  The card polls this (~5s) so its state tracks a client-side send. */
/** A file attached to the real Outlook draft (not inline images). */
export type DraftAttachment = {
  id: string
  name: string
  size: number
  contentType: string
  inline: boolean
}

/** Draft status + live mirror of the real Outlook draft, so the card reflects
 *  edits/attachments/sends made in Superhuman/Outlook. `attachments` + `draft`
 *  are present only while the draft is still open + unsent. */
/** Live state of a self-modification approval card (type 'selfmod'), read from
 *  the promotion engine's ledger. `status` is the engine's latest phase for the
 *  branch: waiting | approved | caught_up | approval_carried | launched |
 *  tests_queued | tests_still_queued | suite_running | gates_passed |
 *  promoting | promoted | rolled_back | refused | killed. */
export type SelfmodCardStatus = {
  status: string
  last_commit_at?: number | null
  stale_files?: string[]
  already_landed?: boolean
  new_modules?: string[]
  detail?: string | null
  approver?: string | null
  at?: number | null
  head_sha?: string
  can_approve: boolean
  task_number?: number | null
  /** A staging server is connected (ECHO_STAGING_SSH/URL) — the card may
   *  offer "Deploy to staging". Staging is a look, never an approval. */
  staging_available?: boolean
  staging?: SelfmodStagingRun | null
  /** Approved by Full Autopilot's auto_commit, not a human tap — `approver`
   *  above is still the real (role-checked) owner email for the ledger, but
   *  the card must say "committed by autopilot", never imply they tapped it. */
  auto_approved?: boolean
  /** Set while Neo is already resolving this refusal — the card says so
   *  instead of offering the button again. Survives reloads and tabs. */
  resolve_ask?: SelfmodResolveAsk | null
  /** Why auto-ship has not shipped this card yet (the poller stamps it). */
  auto_ship_hold?: AutoShipHold | null
  /** An approved run of an OLDER commit of this branch is in flight (the
   *  head moved after that approval). The card shows `detail` and no button:
   *  the server refuses a second approval while that run is alive. */
  shipping_sha?: string | null
}

/** Why an auto-ship card is waiting. Times are epoch seconds; the UI formats
 *  them in the viewer's own zone (lib/selfmod.ts autoShipHoldText). */
export type AutoShipHold =
  | { reason: 'window'; until: number; batch: number; waiting: number }
  | { reason: 'promoting' }
  | { reason: 'load'; load: number | null; max_load: number | null; until: number }
  | { reason: 'skipped'; sha: string; error: string; detail?: string }
  | { reason: 'refused'; at?: number | null; detail?: string }
  | { reason: 'resolving'; sha?: string; attempt?: number; task?: number | null; at?: number | null }
  | { reason: 'stuck'; error?: string }
  | { reason: 'needs_you'; sha?: string; detail?: string }
  | { reason: 'retired'; detail?: string }
  | { reason: 'approved_idle' }
  | { reason: 'retrying'; sha?: string; attempt?: number }
  | { reason: 'environment'; at?: number | null; detail?: string }

/** A recorded "Ask Neo to resolve" tap. Server-held, keyed by branch, and
 *  expired by the ledger moving on — so a second tap is a no-op but a NEW
 *  refusal is still one tap away from being handed back. */
export type SelfmodResolveAsk = {
  branch: string
  asked_by: string
  asked_at: number
  task_number?: number | null
  sha?: string | null
}

/** The branch's newest staging deploy: staging (running) | staged | failed. */
export type SelfmodStagingRun = {
  status: string
  sha?: string | null
  requested_by?: string | null
  detail?: string | null
  at?: number | null
  url?: string | null
}

export type DraftStatus = {
  sent: boolean
  /** Epoch secs of a pending scheduled send, or null when none. */
  scheduled_at?: number | null
  attachments?: DraftAttachment[]
  draft?: { subject: string; to: string[]; cc: string[]; body: string; body_html?: string }
  selfmod?: SelfmodCardStatus
  /** Set (to the provider, e.g. "microsoft") while the server is answering
   *  from memory because that provider's breaker is open — the facts above
   *  are the last it knew, not a fresh look. */
  degraded?: string
}

export function getDraftStatus(
  taskNumber: number | string,
  draftId: string,
  signal?: AbortSignal,
): Promise<DraftStatus> {
  return request(`/tasks/${taskNumber}/drafts/${encodeURIComponent(draftId)}/status`, { signal })
}

const draftBase = (t: number | string, d: string) =>
  `/tasks/${t}/drafts/${encodeURIComponent(d)}/attachments`

/** Current attachments on the backing Outlook draft. */
export function getDraftAttachments(
  taskNumber: number | string,
  draftId: string,
  signal?: AbortSignal,
): Promise<{ attachments: DraftAttachment[]; errors?: Record<string, string> }> {
  return request(draftBase(taskNumber, draftId), { signal })
}

/** Attach a file to the draft (multipart). Returns the refreshed list. */
export function addDraftAttachment(
  taskNumber: number | string,
  draftId: string,
  file: File,
): Promise<{ ok: boolean; attachments: DraftAttachment[] }> {
  const fd = new FormData()
  fd.append('file', file)
  return request(draftBase(taskNumber, draftId), { method: 'POST', body: fd })
}

/** Remove an attachment from the draft. Returns the refreshed list. */
export function deleteDraftAttachment(
  taskNumber: number | string,
  draftId: string,
  attachmentId: string,
): Promise<{ ok: boolean; attachments: DraftAttachment[] }> {
  return request(`${draftBase(taskNumber, draftId)}/${encodeURIComponent(attachmentId)}`, {
    method: 'DELETE',
  })
}

/** Same-origin URL to view/download an attachment's bytes. */
export function draftAttachmentUrl(
  taskNumber: number | string,
  draftId: string,
  attachmentId: string,
): string {
  return `/api${draftBase(taskNumber, draftId)}/${encodeURIComponent(attachmentId)}/content`
}

/** Same-origin URL that renders the attachment in a browser tab — office
 *  documents come back as a server-converted PDF. Chips link here: the raw
 *  /content bytes of a .docx painted as a white page. */
export function draftAttachmentPreviewUrl(
  taskNumber: number | string,
  draftId: string,
  attachmentId: string,
): string {
  return `/api${draftBase(taskNumber, draftId)}/${encodeURIComponent(attachmentId)}/preview`
}

/** One message in the conversation trail above a reply draft. */
export type ThreadAttachment = {
  id: string
  name: string
  contentType: string
  size: number
  inline: boolean
}
export type ThreadMessage = {
  id: string
  from: { name: string; email: string }
  to: { name: string; email: string }[]
  cc: { name: string; email: string }[]
  date: string
  subject: string
  snippet: string
  body: string
  /** Sanitized rich body, only for table mail. */
  body_html?: string
  is_draft: boolean
  attachments: ThreadAttachment[]
}

/** Prior emails in the conversation this draft replies into (oldest→newest),
 *  for the collapsed-trail view. Empty when there's no backing conversation. */
export function getDraftThread(
  taskNumber: number | string,
  draftId: string,
  signal?: AbortSignal,
): Promise<{ messages: ThreadMessage[]; errors: Record<string, string> }> {
  return request(`/tasks/${taskNumber}/drafts/${encodeURIComponent(draftId)}/thread`, { signal })
}

/** Exactly what the card displayed at Send time. The server re-applies it to
 *  the backing draft before transmitting, so a send can never carry edits the
 *  brain made underneath the user after their last poll (WYSIWYG send). */
export type DraftSendSnapshot = {
  to?: string[]
  cc?: string[]
  bcc?: string[]
  subject?: string
  body?: string
  /** The rich body on screen — sent instead of `body`. */
  body_html?: string
  /** The whole card as displayed (lib/shownCard). Not an edit: the server
   *  compares it and refuses (`card_changed`) when the card is another one. */
  shown?: Record<string, unknown>
}

function tapBody(snapshot?: DraftSendSnapshot): Record<string, unknown> {
  if (!snapshot) return {}
  const { shown, ...fields } = snapshot
  return { snapshot: fields, ...(shown ? { shown } : {}) }
}

/** Live content behind a hub "thread" card: ANOTHER task's latest Neo
 *  message plus the cards still awaiting the person. Deliberately fetched
 *  rather than copied into the card meta — a snapshot of another thread is
 *  wrong the moment that thread moves. Access is re-checked server-side
 *  against the viewer's session on the TARGET task. */
export type ThreadCardPayload = {
  ok: boolean
  task_number: number
  title?: string | null
  subtitle?: string | null
  icon_url?: string | null
  status?: string | null
  is_live?: boolean
  unread?: boolean
  url: string
  last: Msg | null
  /** The exchange since Neo last spoke: Neo's latest message plus every
   *  reply after it — so a reply sent from the hub card stays visible in the
   *  card until Neo's answer supersedes it. */
  tail?: Msg[]
  /** The thread's live progress beat (e.g. "⏳ Working — using Bash") while
   *  the worker is mid-turn; null/absent otherwise. */
  working?: string | null
  cards: Msg[]
}

export function getThreadCard(
  taskNumber: number | string,
  signal?: AbortSignal,
): Promise<ThreadCardPayload> {
  return request(`/tasks/${taskNumber}/threadcard`, { signal })
}

/** A pinned card (the pin dock): a POINTER the server re-resolves on every
 *  read — `message` is the card's live newest row, `available` false when the
 *  viewer can no longer read the task (then title is the bare "Task N"). */
export type Pin = {
  task: number
  card_id: string
  pinned_at: number
  url: string
  available: boolean
  title: string
  message: Msg | null
  /** card_id "pane": the thread's right-pane browser, reopenable after a
   *  reload ("pin anything"). */
  pane?: { url: string; platform?: string; runtime?: string } | null
}

/** The pin id of the thread's right-pane browser (one per thread). */
export const PANE_PIN_ID = 'pane'

/** The pin id of one plain chat message. */
export function messagePinId(rowId: number | string): string {
  return `msg:${rowId}`
}

export function getPins(signal?: AbortSignal): Promise<{ ok: boolean; pins: Pin[] }> {
  return request('/pins', { signal })
}

/** One card resolved to its newest row (a popped-out card window). */
export function getCard(
  taskNumber: number | string,
  cardId: string,
  signal?: AbortSignal,
): Promise<{ ok: boolean; task: number; title: string; message: Msg }> {
  return request(`/tasks/${Number(taskNumber)}/cards/${encodeURIComponent(cardId)}`, { signal })
}

export function addPin(
  taskNumber: number | string,
  cardId: string,
  extra?: { url?: string; platform?: string; runtime?: string },
): Promise<{ ok: boolean }> {
  return request('/pins', {
    method: 'POST',
    body: JSON.stringify({ ...(extra ?? {}), task: Number(taskNumber), card_id: cardId }),
  })
}

export function removePin(
  taskNumber: number | string,
  cardId: string,
): Promise<{ ok: boolean }> {
  return request('/pins/remove', {
    method: 'POST',
    body: JSON.stringify({ task: Number(taskNumber), card_id: cardId }),
  })
}

export function sendDraft(
  taskNumber: number | string,
  draftId: string,
  snapshot?: DraftSendSnapshot,
): Promise<{ ok: boolean }> {
  return request(`/tasks/${taskNumber}/drafts/${encodeURIComponent(draftId)}/send`, {
    method: 'POST',
    ...(snapshot ? { body: JSON.stringify(tapBody(snapshot)) } : {}),
  })
}

/** Availability window for the schedule card's expanded view: the owner's events
 *  + attendee busy blocks, all times in the server-declared time_zone. */
export type AvailabilityWindow = {
  events: { start: string; end: string; subject: string; local_label: string; all_day: boolean }[]
  busy: Record<string, { start: string; end: string; status: string }[]>
  time_zone: string
}

export function getAvailability(
  taskNumber: number | string,
  start: string,
  end: string,
  attendees: string[],
  signal?: AbortSignal,
): Promise<AvailabilityWindow> {
  const q = new URLSearchParams({ start, end, attendees: attendees.join(',') })
  return request(`/tasks/${taskNumber}/availability?${q}`, { signal })
}

/** Book one slot from a schedule card — creates the real event (invites go
 *  out via Exchange) and returns the updated card meta. */
export function bookScheduleSlot(
  taskNumber: number | string,
  rowId: number,
  slot: { start: string; end: string },
): Promise<{ ok: boolean; meta?: Record<string, unknown> }> {
  return request(`/tasks/${taskNumber}/schedule/${rowId}/book`, {
    method: 'POST',
    body: JSON.stringify({ slot }),
  })
}

/** Reply / Reply-all / Forward from a rendered email card. The server has
 *  Exchange compute recipients + quoted chain (deterministic). One open reply
 *  per card: a repeat tap returns the existing draft (`reused`), a mode
 *  switch replaces it in place. */
export function replyFromCard(
  taskNumber: number | string,
  draftId: string,
  mode: 'reply' | 'reply_all' | 'forward',
): Promise<{ ok: boolean; draft_id?: string; row_id?: number; reused?: boolean }> {
  return request(`/tasks/${taskNumber}/drafts/${encodeURIComponent(draftId)}/reply`, {
    method: 'POST',
    body: JSON.stringify({ mode }),
  })
}

/** Discard a draft: removes the card + deletes the backing mailbox draft. */
export function discardDraft(
  taskNumber: number | string,
  draftId: string,
): Promise<{ ok: boolean }> {
  return request(`/tasks/${taskNumber}/drafts/${encodeURIComponent(draftId)}`, {
    method: 'DELETE',
  })
}

export function confirmAction(
  taskNumber: number | string,
  actionId: string,
): Promise<{ ok: boolean }> {
  return request(
    `/tasks/${taskNumber}/actions/${encodeURIComponent(actionId)}/confirm`,
    { method: 'POST' },
  )
}

/** Decline a confirm card: it renders as dismissed and the action never runs. */
export function dismissAction(
  taskNumber: number | string,
  actionId: string,
): Promise<{ ok: boolean }> {
  return request(
    `/tasks/${taskNumber}/actions/${encodeURIComponent(actionId)}/dismiss`,
    { method: 'POST' },
  )
}

/** Toggle the signed-in viewer's reaction on a message: adds it if absent,
 *  removes it if they'd already reacted with that emoji. Returns the
 *  message's full aggregated reaction list after the toggle. */
export function toggleReaction(
  taskNumber: number | string,
  messageId: number | string,
  emoji: string,
): Promise<{ ok: boolean; added: boolean; reactions: ReactionSummary[] }> {
  return request(
    `/tasks/${taskNumber}/messages/${encodeURIComponent(String(messageId))}/reactions`,
    { method: 'POST', body: JSON.stringify({ emoji }) },
  )
}

/** Batch-refresh reactions for messages already on screen — called when a
 *  poll's `reactions_version` advances without delivering new messages
 *  (toggling a reaction writes no message row, so the plain since-id poll
 *  never surfaces it on its own). */
export function fetchReactionsBatch(
  taskNumber: number | string,
  messageIds: (number | string)[],
): Promise<{ reactions: Record<string, ReactionSummary[]> }> {
  if (messageIds.length === 0) return Promise.resolve({ reactions: {} })
  const ids = messageIds.map(String).join(',')
  return request(`/tasks/${taskNumber}/reactions?ids=${encodeURIComponent(ids)}`)
}

/** Edit the signed-in viewer's OWN message. The server is
 *  author-only and returns the re-projected row (new body + edit history). */
export function editMessage(
  taskNumber: number | string,
  messageId: number | string,
  body: string,
): Promise<{ ok: boolean; unchanged?: boolean; message?: Msg | null; material?: boolean; woke?: boolean }> {
  return request(
    `/tasks/${taskNumber}/messages/${encodeURIComponent(String(messageId))}`,
    { method: 'PATCH', body: JSON.stringify({ body }) },
  )
}

/** Refetch already-loaded messages that were edited — called when a poll's
 *  `edits_version` advances (an edit rewrites a row; the since-id poll never
 *  re-sends it). Only ids that actually have edits come back. */
export function fetchEditedMessages(
  taskNumber: number | string,
  messageIds: (number | string)[],
): Promise<{ messages: Msg[] }> {
  if (messageIds.length === 0) return Promise.resolve({ messages: [] })
  const ids = messageIds.map(String).join(',')
  return request(`/tasks/${taskNumber}/edits?ids=${encodeURIComponent(ids)}`)
}

/** This account's most-used reaction emoji (account-scoped, not
 *  per-browser) — feeds the picker's "Frequently used" row. */
export function fetchRecentEmojis(): Promise<{ emojis: string[] }> {
  return request('/emojis/recent')
}

/** Set (or clear) the signed-in viewer's thumbs verdict on a Neo message.
 *  Repeating the stored verdict toggles it off server-side; null clears.
 *  Returns the message's full feedback list after the write. */
export function setMessageFeedback(
  taskNumber: number | string,
  messageId: number | string,
  verdict: 'up' | 'down' | null,
): Promise<{ ok: boolean; feedback: FeedbackSummary[] }> {
  return request(
    `/tasks/${taskNumber}/messages/${encodeURIComponent(String(messageId))}/feedback`,
    { method: 'POST', body: JSON.stringify({ verdict }) },
  )
}

/**
 * Submit a SECRET_CARD's values. The values go STRAIGHT to the backend writer
 * and never enter the model's context. Only the card's declared field keys are
 * accepted; the write target is resolved server-side from the stored card.
 */
export function submitSecret(
  taskNumber: number | string,
  cardId: string,
  values: Record<string, string>,
): Promise<{ ok: boolean; error?: string; field?: string }> {
  return request(
    `/tasks/${taskNumber}/secret/${encodeURIComponent(cardId)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ values }),
    },
  )
}

/* ------------------------- Connection-borrow requests ---------------------- */

/**
 * One "may I use your shared sign-in?" request. Never carries a token, only
 * who asks, for what and why. `status` is pending|approved|denied.
 */
export type BorrowRequest = {
  id: string
  requester_email: string
  owner_email: string
  slug: string
  label: string
  reason?: string | null
  status: 'pending' | 'approved' | 'denied' | string
  created_at: number
  resolved_at?: number | null
  resolved_by?: string | null
}

/** Somebody an owner of this sign-in said yes to; it lasts until taken back. */
export type BorrowGrant = {
  slug: string
  label: string
  borrower_email: string
  granted_by: string
  since: number
}

/** Somebody whose Neo used this sign-in before its owner was asked first. */
export type PastUse = { slug: string; label: string; person: string; last_used: number | null }

/** GET /api/connections/borrow-requests — the caller's two-sided view. */
export type BorrowRequestsPayload = {
  incoming: BorrowRequest[] // waiting for the caller's answer
  outgoing: BorrowRequest[] // what the caller asked for (their status)
  past?: PastUse[] // used before this update, waiting for the caller's answer
  granted: BorrowGrant[] // who may use the caller's sign-ins right now
}

export function getBorrowRequests(signal?: AbortSignal): Promise<BorrowRequestsPayload> {
  return request('/connections/borrow-requests', { signal })
}

/** Ask to use a shared sign-in set to "Ask me first" (the server finds its owner). */
export function requestBorrow(
  slug: string,
  reason?: string,
): Promise<{ request: BorrowRequest }> {
  return request(`/connections/${encodeURIComponent(slug)}/request-borrow`, {
    method: 'POST',
    body: JSON.stringify({ reason: reason ?? '' }),
  })
}

/** Owner-only: say yes. That person can use it until the yes is taken back. */
export function approveBorrow(id: string): Promise<{ request: BorrowRequest }> {
  return request(`/connections/borrow-requests/${encodeURIComponent(id)}/approve`, { method: 'POST' })
}

/** Owner-only: say no. */
export function denyBorrow(id: string): Promise<{ request: BorrowRequest }> {
  return request(`/connections/borrow-requests/${encodeURIComponent(id)}/deny`, { method: 'POST' })
}

/** Owner-only: yes or no for somebody who used the sign-in before this update. */
export function answerPastUse(slug: string, email: string, approve: boolean): Promise<{ ok: boolean }> {
  return request(`/connections/${encodeURIComponent(slug)}/past-use`, {
    method: 'POST',
    body: JSON.stringify({ email, approve }),
  })
}

/** Owner-only: end one person's yes. */
export function takeBackBorrow(slug: string, email: string): Promise<{ ok: boolean }> {
  return request(`/connections/${encodeURIComponent(slug)}/take-back`, {
    method: 'POST',
    body: JSON.stringify({ email }),
  })
}

/** What the signed-in viewer can do about one connection's shared sign-in.
 *  Only a hint for the page: the server decides again on every call. */
export type SharingAccess = {
  can_change: boolean
  state?: 'open' | 'approved' | 'asked' | 'declined' | 'ask' | 'closed'
  owner?: string | null
}

// --- Multiplayer: participants + connection sharing ----

export type Participant = {
  email: string
  /** Their name on file; empty when there is none. */
  name?: string
  via?: string
  /** Guest-link state — present only when the org setting is on. */
  guest_link?: 'active' | 'revoked' | 'expired' | null
}

export function getParticipants(
  taskNumber: number | string,
  signal?: AbortSignal,
): Promise<{ owner: string; owner_name?: string; participants: Participant[]; guest_links_enabled?: boolean }> {
  return request(`/tasks/${taskNumber}/participants`, { signal })
}

export type AddParticipantResult = {
  ok: boolean
  invited?: boolean
  /** Recipient already has an org account (can sign in). */
  recipient_in_org?: boolean
  /** Sharer is admin+ and the recipient has NO org account — the UI should
   *  offer a one-tap "add to org". */
  can_invite_to_org?: boolean
  /** Domain rule: org domain → 'member', external → 'guest'. */
  suggested_role?: 'member' | 'guest'
}

export function addParticipant(
  taskNumber: number | string, email: string,
): Promise<AddParticipantResult> {
  return request(`/tasks/${taskNumber}/participants`, {
    method: 'POST',
    body: JSON.stringify({ email }),
  })
}

/** Invite someone to the org (POST /api/org/members — admin+ gated server-side). */
export function inviteToOrg(
  email: string, role: 'member' | 'guest' | 'admin' = 'member',
): Promise<{ member: unknown; email_sent?: boolean }> {
  return request('/org/members', {
    method: 'POST',
    body: JSON.stringify({ email, role }),
  })
}

export function removeParticipant(taskNumber: number | string, email: string): Promise<{ ok: boolean }> {
  return request(`/tasks/${taskNumber}/participants/${encodeURIComponent(email)}`, { method: 'DELETE' })
}

/** Turn off this person's guest link. The share itself stays. */
export function revokeGuestLink(taskNumber: number | string, email: string): Promise<{ ok: boolean; revoked: number }> {
  return request(`/tasks/${taskNumber}/participants/${encodeURIComponent(email)}/guest-link`, { method: 'DELETE' })
}

// --- "Anyone with the link" per-attachment sharing ------------
// Thread attachments are login-gated to thread members by default; only a
// file the owner (or a super admin) explicitly shares carries a working ?sig=.

export type AttachmentShares = {
  can_manage: boolean
  shares: { filename: string; created_by?: string; created_at: number; expires_at?: number | null }[]
}

export function getAttachmentShares(taskNumber: number | string): Promise<AttachmentShares> {
  return request(`/tasks/${taskNumber}/attachment-shares`)
}

export function shareAttachmentPublic(
  taskNumber: number | string, filename: string,
): Promise<{ ok: boolean; url: string; filename: string }> {
  return request(`/tasks/${taskNumber}/attachment-shares`, {
    method: 'POST',
    body: JSON.stringify({ filename }),
  })
}

export function unshareAttachmentPublic(
  taskNumber: number | string, filename: string,
): Promise<{ ok: boolean; removed: boolean }> {
  return request(
    `/tasks/${taskNumber}/attachment-shares/${encodeURIComponent(filename)}`,
    { method: 'DELETE' },
  )
}

export type SharingPolicy = 'personal' | 'approve' | 'org'

/** One runtime app record, as the app list needs it. */
export type OrgApp = {
  slug: string
  display_name: string
  kind: string
  identity_mode: string
  category?: string
  api_base_url?: string | null
  login_url?: string | null
  api_docs?: string | null
  note?: string | null
  /** Set when this app can be a Home dashboard card. mode "widget" iframes
   *  the app's own UI (per-viewer token, so auth stays per user), "launcher"
   *  is an icon shortcut, "auto" picks widget iff the app ships a UI. */
  dashboard?: {
    mode?: 'auto' | 'widget' | 'launcher' | 'stat' | 'builtin'
    subtitle?: string
    /** which key of the app's data store the "stat" card reads */
    data_key?: string
    /** a page inside the app's UI that the widget frames instead of
     *  index.html — the compact card an app ships for Home */
    path?: string
    /** set on a GOVERNANCE record for a built-in tile (e.g. "clients"):
     *  the tile renders natively; this record only decides who sees it.
     *  Such records are managed from the apps gallery, not added as
     *  app:<slug> cards — the picker lists the built-in instead. */
    builtin?: string
  } | null
  /** who owns it — records are owned by a person, built-ins are not */
  _owner?: string | null
  /** private | org | org_guests  ("public" is refused server-side) */
  _visibility?: string
  /** individually shared addresses */
  _shared_with?: string[]
  /** whether this app ships a UI you can open (it has an index.html) */
  _has_ui?: boolean
  /** The app's logo: its own shipped icon, else a generated one. */
  _icon_url?: string
  /** the app's own hostname, when it has one and the deployment is configured */
  _ui_host?: string | null
  /** co-owners the owner appointed — they manage the app like the owner */
  _owners?: string[]
  /** org group ids the app is shared with (membership resolves live) */
  _group_shares?: number[]
  /** archived = hidden from the gallery/launcher, restorable by a manager */
  _archived?: boolean
  /** An app that ships with Neo: what removing it does. It can be added back. */
  _remove_note?: string
}

/** One org group — a named set of people admins maintain in Settings and
 *  anyone can share an app with. */
export type OrgGroup = {
  id: number
  name: string
  member_count?: number
  members?: string[]
  created_by?: string
}

/** Where an app's UI actually opens.
 *
 *  Deliberately a POST that mints a fresh capability URL per launch rather
 *  than a link the list already knows: the token carries (app, viewer) and
 *  expires, so it is minted for the person clicking, at the moment they
 *  click. Handing it out with the list would put a long-lived credential in
 *  every page load that never opens anything. */
export type AppLaunch = {
  url?: string
  /** The compact page the Home widget frames instead of the whole app —
   *  present only when the record names one (dashboard.path). */
  card_url?: string
  host?: string
  expires_in?: number
  error?: string
  detail?: string
}

/** What the thread's app card shows: which app, what version, when it last
 *  changed. Read live on every render — `null` when this viewer may not see
 *  the app (the server answers 404, never 403, so a card pasted into a thread
 *  can't be used to learn that an app exists). */
export type AppSummary = {
  slug: string
  display_name: string
  icon: string | null
  category: string | null
  kind: string | null
  archived: boolean
  version: number
  files: number
  bytes: number
  entry: string | null
  updated_at: number | null
  can_open: boolean
  can_manage: boolean
  host: string | null
}

export async function appSummary(slug: string): Promise<AppSummary | null> {
  const r = await fetch(`/api/apps/${encodeURIComponent(slug)}/summary`, {
    credentials: 'include',
  })
  if (!r.ok) return null
  return (await r.json()) as AppSummary
}

export async function mintAppUrl(slug: string): Promise<AppLaunch> {
  const r = await fetch(`/api/apps/${encodeURIComponent(slug)}/ui/token`, {
    method: 'POST',
    credentials: 'include',
  })
  const body = await r.json().catch(() => ({}))
  return (body ?? {}) as AppLaunch
}

/** A natively-rendered dashboard card.
 *
 *  The server normalises whatever the app stored into exactly these fields,
 *  so nothing an app script wrote reaches the page unchecked — and a card
 *  that is only a number needs no iframe, no app host, and no frame-src.
 *  Values arrive pre-formatted (the server knows the currency); `as_of` is
 *  epoch seconds. */
export type AppCard = {
  slug?: string
  key?: string
  /** the headline figure, already formatted — null when nothing is stored */
  value: string | null
  label: string | null
  rows: {
    id: string | null
    label: string | null
    detail: string | null
    value: string | null
    as_of: number | null
    /** this feed has not reported a figure yet — NOT the same as zero */
    pending: boolean
  }[]
  as_of: number | null
  note: string | null
  /** Optional stacked daily series (e.g. spend by model by day). The server
   *  sanitises it to this closed shape — days and every series the same
   *  length, values >= 0 — or sends null. */
  chart: {
    unit: string | null
    days: string[]
    series: { name: string; values: number[] }[]
  } | null
  /** nothing stored yet: render "waiting for its first run", not a blank */
  empty: boolean
  error?: string
}

export async function getAppCard(slug: string): Promise<AppCard> {
  const r = await fetch(`/api/apps/${encodeURIComponent(slug)}/card`, {
    credentials: 'include',
  })
  const body = await r.json().catch(() => ({}))
  if (!r.ok) throw new Error((body as AppCard)?.error || `http ${r.status}`)
  return body as AppCard
}

/** Run an app's own script now, as you. The server lands the result in the
 *  card the record writes to, so a hand refresh moves the number. */
export async function runApp(slug: string): Promise<{ ok?: boolean; error?: string }> {
  const r = await fetch(`/api/apps/${encodeURIComponent(slug)}/run`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: '{}',
  })
  const body = await r.json().catch(() => ({}))
  return (body ?? {}) as { ok?: boolean; error?: string }
}

export type AppUiFile = {
  path: string
  content_type: string
  sha256: string
  bytes: number
  version: number
  updated_by: string
  updated_at: number
}

export type AppUiManifest = {
  slug: string
  files: AppUiFile[]
  can_manage?: boolean
  host?: string | null
  configured?: boolean
  file_count?: number
  bytes?: number
  entry?: string | null
  version?: number
  error?: string
}

export async function getAppUi(
  slug: string,
  signal?: AbortSignal,
): Promise<AppUiManifest | null> {
  const r = await fetch(`/api/apps/${encodeURIComponent(slug)}/ui`, {
    credentials: 'include',
    signal,
  })
  if (!r.ok) return null
  return (await r.json()) as AppUiManifest
}

/** Runtime app records visible to the signed-in person (built-ins are NOT
 *  here — they belong to the deployment and have no owner to show). */
export async function listOrgApps(signal?: AbortSignal, opts?: { strict?: boolean }): Promise<OrgApp[]> {
  const r = await fetch('/api/org/apps', { credentials: 'include', signal })
  // strict: a failed load (Neo restarting, a 502) is an ERROR, not "you have
  // no apps" - the Apps grid must not paint and cache an empty list from it.
  if (!r.ok) {
    if (opts?.strict) throw new Error(`org apps ${r.status}`)
    return []
  }
  const body = await r.json()
  return (body?.apps ?? []) as OrgApp[]
}

/** Who can SEE this app. Distinct from setConnectionSharing, which is who may
 *  use its CREDENTIAL — conflating the two is how an account gets leaked. */
export async function setAppVisibility(
  slug: string,
  visibility: 'private' | 'org' | 'org_guests',
): Promise<{ ok?: boolean; error?: string }> {
  const r = await fetch(`/api/org/apps/${encodeURIComponent(slug)}/visibility`, {
    method: 'PATCH',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ visibility }),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

/** Share an app with ONE named person — the "specified users" axis, which is
 *  independent of visibility: an app can stay private and still be shared
 *  with three named people. Owner only; the server refuses anyone else. */
export async function shareOrgApp(
  slug: string,
  email: string,
): Promise<{ ok?: boolean; shared_with?: string[]; error?: string }> {
  const r = await fetch(`/api/org/apps/${encodeURIComponent(slug)}/share`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

/** Take a named person's access away again. Revocation is immediate: their
 *  next request for the app 404s. */
export async function unshareOrgApp(
  slug: string,
  email: string,
): Promise<{ ok?: boolean; shared_with?: string[]; error?: string }> {
  const r = await fetch(
    `/api/org/apps/${encodeURIComponent(slug)}/share/${encodeURIComponent(email)}`,
    { method: 'DELETE', credentials: 'include' },
  )
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

/** Partially edit an app you own. Only the fields you pass change. */
/** The link to hand someone for an app: Neo's own page for it, which
 *  resolves per viewer (the app host's token URLs are per person and expire,
 *  so they are never the thing to share). */
export function appShareLink(slug: string): string {
  return `${window.location.origin}${import.meta.env.BASE_URL}apps/${encodeURIComponent(slug)}`
}

export type OrgAppPermission = {
  permission: string
  granted: boolean
  /** What the person says yes to, spelled out for this app. */
  description?: string
  granted_by?: string | null
  granted_at?: number | null
  /** What a yes covers, sent back with it so a changed app is not approved. */
  seen?: string | null
  [k: string]: unknown
}
export async function getOrgAppPermissions(
  slug: string, signal?: AbortSignal,
): Promise<{ permissions: OrgAppPermission[]; vocabulary: Record<string, string> }> {
  return request(`/org/apps/${encodeURIComponent(slug)}/permissions`, { signal })
}
export async function setOrgAppPermission(
  slug: string, permission: string, granted: boolean, seen?: string | null,
): Promise<{ ok?: boolean; error?: string }> {
  return request(`/org/apps/${encodeURIComponent(slug)}/permissions`, {
    method: 'POST', body: JSON.stringify({ permission, granted, ...(seen ? { seen } : {}) }),
  })
}

export async function updateOrgApp(
  slug: string,
  changes: Record<string, unknown>,
): Promise<{ ok?: boolean; app?: OrgApp; error?: string }> {
  const r = await fetch(`/api/org/apps/${encodeURIComponent(slug)}`, {
    method: 'PATCH',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(changes),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

/** Clone a shared app as a private one you own. Credentials are not copied. */
export async function copyOrgApp(
  slug: string,
): Promise<{ ok?: boolean; app?: OrgApp; error?: string }> {
  const r = await fetch(`/api/org/apps/${encodeURIComponent(slug)}/copy`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

/** Ask the owner to change their app, instead of a dead end. */
export async function suggestOrgAppChange(
  slug: string,
  note: string,
): Promise<{ ok?: boolean; notified?: string | null; error?: string }> {
  const r = await fetch(`/api/org/apps/${encodeURIComponent(slug)}/suggest`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ note }),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

/** Open a thread that already knows which app it is about.
 *  Edit-or-admin only (owner, co-owner, super admin) — a viewer who can only
 *  SEE the app gets 403 and should be offered `suggestOrgAppChange` instead. */
export async function chatAboutOrgApp(
  slug: string,
): Promise<{ ok?: boolean; task_number?: number; url?: string; error?: string; detail?: string }> {
  const r = await fetch(`/api/org/apps/${encodeURIComponent(slug)}/chat`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

/** Archive (or restore) an app — hidden from the gallery, nothing destroyed.
 *  Same gate as delete: owner, co-owner, or super admin. */
export async function setOrgAppArchived(
  slug: string,
  archived: boolean,
): Promise<{ ok?: boolean; archived?: boolean; error?: string }> {
  const r = await fetch(`/api/org/apps/${encodeURIComponent(slug)}/archive`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ archived }),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

/** Delete an app for good — record, files, data, shares and grants. */
export async function deleteOrgApp(
  slug: string,
): Promise<{ ok?: boolean; removed?: boolean; error?: string }> {
  const r = await fetch(`/api/org/apps/${encodeURIComponent(slug)}`, {
    method: 'DELETE',
    credentials: 'include',
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

/** Appoint a co-owner — they manage (edit/share/archive/delete) like the
 *  owner. Only the owner or a super admin may appoint or remove. */
export async function addOrgAppOwner(
  slug: string,
  email: string,
): Promise<{ ok?: boolean; owners?: string[]; error?: string }> {
  const r = await fetch(`/api/org/apps/${encodeURIComponent(slug)}/owners`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

export async function removeOrgAppOwner(
  slug: string,
  email: string,
): Promise<{ ok?: boolean; owners?: string[]; error?: string }> {
  const r = await fetch(
    `/api/org/apps/${encodeURIComponent(slug)}/owners/${encodeURIComponent(email)}`,
    { method: 'DELETE', credentials: 'include' },
  )
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

/** Share an app with an org GROUP — membership resolves live, so joining the
 *  group grants access and leaving revokes it, with no per-app cleanup. */
export async function shareOrgAppGroup(
  slug: string,
  groupId: number,
): Promise<{ ok?: boolean; group_shares?: number[]; error?: string }> {
  const r = await fetch(`/api/org/apps/${encodeURIComponent(slug)}/share`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ group_id: groupId }),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

export async function unshareOrgAppGroup(
  slug: string,
  groupId: number,
): Promise<{ ok?: boolean; group_shares?: number[]; error?: string }> {
  const r = await fetch(
    `/api/org/apps/${encodeURIComponent(slug)}/share-group/${groupId}`,
    { method: 'DELETE', credentials: 'include' },
  )
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

/** The org's groups — any signed-in member may list them (you need the names
 *  to share with one); only admins create/edit them in Settings. */
export async function listOrgGroups(signal?: AbortSignal): Promise<OrgGroup[]> {
  const r = await fetch('/api/org/groups', { credentials: 'include', signal })
  if (!r.ok) return []
  const body = await r.json().catch(() => null)
  return (body?.groups ?? []) as OrgGroup[]
}

export async function getOrgGroup(
  id: number,
  signal?: AbortSignal,
): Promise<OrgGroup | null> {
  const r = await fetch(`/api/org/groups/${id}`, { credentials: 'include', signal })
  if (!r.ok) return null
  const body = await r.json().catch(() => null)
  return (body?.group ?? null) as OrgGroup | null
}

export async function createOrgGroup(
  name: string,
): Promise<{ ok?: boolean; group?: OrgGroup; error?: string }> {
  const r = await fetch('/api/org/groups', {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

export async function renameOrgGroup(
  id: number,
  name: string,
): Promise<{ ok?: boolean; group?: OrgGroup; error?: string }> {
  const r = await fetch(`/api/org/groups/${id}`, {
    method: 'PATCH',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

export async function deleteOrgGroup(
  id: number,
): Promise<{ ok?: boolean; removed?: boolean; error?: string }> {
  const r = await fetch(`/api/org/groups/${id}`, {
    method: 'DELETE',
    credentials: 'include',
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

export async function addOrgGroupMember(
  id: number,
  email: string,
): Promise<{ ok?: boolean; group?: OrgGroup; error?: string }> {
  const r = await fetch(`/api/org/groups/${id}/members`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

export async function removeOrgGroupMember(
  id: number,
  email: string,
): Promise<{ ok?: boolean; group?: OrgGroup; error?: string }> {
  const r = await fetch(
    `/api/org/groups/${id}/members/${encodeURIComponent(email)}`,
    { method: 'DELETE', credentials: 'include' },
  )
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

/** Remember which browser runtime a connection should default to.
 *  The picker was per-sign-in state, so a site that MUST run on a real device
 *  (some sites refuse a server) had to be re-chosen every single time. */
export async function setConnectionRuntime(
  slug: string,
  runtime: string,
): Promise<{ ok?: boolean; error?: string }> {
  const r = await fetch(`/api/connections/${encodeURIComponent(slug)}/runtime`, {
    method: 'PATCH',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ runtime }),
  })
  return r.json().catch(() => ({ error: `HTTP ${r.status}` }))
}

export function setConnectionSharing(slug: string, policy: SharingPolicy): Promise<{ ok: boolean; warning?: string }> {
  return request(`/integrations/${encodeURIComponent(slug)}/sharing`, {
    method: 'PATCH',
    body: JSON.stringify({ policy }),
  })
}

/** Switch the active account to another signed-in identity, then hard-reload
 *  with caches cleared (the outgoing account's rendered data must not flash
 *  for the incoming one on a shared device). */
export async function switchAccount(email: string): Promise<{ ok: boolean }> {
  const res = await fetch('/auth/switch', {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
  })
  if (!res.ok) throw new ApiError(res.status, 'switch failed')
  notePaintUser(email)
  return res.json()
}

export type AccountDeletion = {
  email: string
  counts: {
    threads: number; threads_handed_over: number; apps: number; apps_handed_over: number
    devices: number; reminders: number; saved_logins: number; connections: number
    /** Sign-ins this person disconnected earlier, still set aside. */
    disconnected?: number
  }
  /** Ownership has to move first. */
  blocked: 'main_owner' | 'last_owner' | 'handing_over' | null
  /** Only for the main owner: who could take over. */
  hand_over?: {
    possible: boolean
    why: 'server_fixed' | 'nobody' | null
    people: { email: string; name: string }[]
    confirm_word: string
  }
  handed_to: string[]
  proof: 'password' | 'recent' | 'sign_in_again'
  confirm_word: string
}

/** What deleting the signed-in person's account would do. Changes nothing. */
export function getAccountDeletion(): Promise<AccountDeletion> {
  return request('/me/account/deletion')
}

export function deleteMyAccount(confirm: string, password: string): Promise<{ ok: boolean; active: string | null }> {
  return request('/me/account/delete', { method: 'POST', body: JSON.stringify({ confirm, password }) })
}

/** The main owner makes another super admin the main owner. */
export function handOverMainOwner(to: string, confirm: string, password: string): Promise<{ ok: boolean; main_owner: string }> {
  return request('/me/account/hand-over', { method: 'POST', body: JSON.stringify({ to, confirm, password }) })
}

export interface AiCompany {
  service: string
  name: string
  /** What Neo sends it, in the server's words. */
  sends: string
  agreed: boolean
  /** Connected, and this person was never asked about it. */
  new: boolean
}
export interface AiCompanies {
  companies: AiCompany[]
  answered: boolean
  answered_at: number | null
  /** Stop and ask before going on. */
  ask: boolean
}

export function getAiCompanies(): Promise<AiCompanies> {
  return request('/me/ai-companies')
}

export function answerAiCompanies(shown: string[], agreed: string[]): Promise<AiCompanies> {
  return request('/me/ai-companies', { method: 'POST', body: JSON.stringify({ shown, agreed }) })
}

export async function logoutOne(email: string): Promise<{ ok: boolean; active?: string | null }> {
  const res = await fetch('/auth/logout-one', {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
  })
  if (!res.ok) throw new ApiError(res.status, 'logout failed')
  clearPaintCache(email)
  const out = await res.json()
  if (out && out.active == null) forgetLogin()
  return out
}

// --- Phone connection ----------------------------------

export type PhoneConfig = {
  echo_number?: string | null
  callback_number?: string | null
  allowed_callers: string[]
}

export function getPhone(signal?: AbortSignal): Promise<PhoneConfig> {
  return request('/phone', { signal })
}

export function patchPhone(cfg: Partial<PhoneConfig>): Promise<{ ok: boolean; phone: PhoneConfig }> {
  return request('/phone', { method: 'PATCH', body: JSON.stringify(cfg) })
}

export function searchPhoneNumbers(areaCode: string): Promise<{ numbers: { number: string; friendly: string; locality: string; region: string }[] }> {
  return request(`/phone/available?area_code=${encodeURIComponent(areaCode)}`)
}

export function claimPhoneNumber(number: string): Promise<{ ok: boolean; echo_number?: string }> {
  return request('/phone/claim', { method: 'POST', body: JSON.stringify({ number }) })
}

/** Stop a running turn now: kills the worker, marks the task done. */
export function stopTask(taskNumber: number | string): Promise<{ ok: boolean; killed: number }> {
  return request(`/tasks/${taskNumber}/stop`, { method: 'POST' })
}

export type TaskWorkerStatus = 'queued' | 'running' | 'waiting_you' | 'done' | 'failed' | 'possibly_hung'

/** One tile in the task's worker panel: the turn, a detached
 *  job, or a background Pane Pilot run. Times are epoch seconds. */
export type TaskWorkerItem = {
  id: string
  kind: 'turn' | 'job' | 'pane'
  name: string
  status: TaskWorkerStatus
  started_at: number | null
  finished_at?: number | null
  last_activity_at: number | null
  /** Last log line, server-redacted, at most 200 chars. */
  last_line: string | null
  /** Jobs: what the job's own Claude sessions cost (from its cost.json);
   *  null for older jobs, non-Claude jobs and jobs still running. */
  cost_usd: number | null
  /** True when other Claude paths may have spent too: the tile shows ">=". */
  cost_lower_bound?: boolean | null
  /** What the figure is, in words (the tile's tooltip). */
  cost_note?: string | null
  device: string | null
  /** Job/turn: unused. Pane run: the SITE its tab is on now (hostname). */
  tab: string | null
  stoppable?: boolean
  /** Pane runs: the background run id the Stop targets. */
  run?: string
  /** Which Claude model it runs. NEVER guessed: null when the
   *  server could not read one (Pane Pilot, a bash-only job, an unflagged
   *  claude with no transcript yet). */
  model?: TaskWorkerModel | null
  /** Real activity per bucket for the tile background; null = no data. */
  heartbeat?: TaskWorkerHeartbeat | null
}

export type TaskWorkerModel = {
  /** Exact model ids, most-used first. */
  ids: string[]
  /** Friendly name of ids[0] (an unknown id is shown raw). */
  label: string
  labels: string[]
  /** transcript = the model that answered; requested = a --model flag not
   *  yet confirmed by a transcript; turn = the turn's own result file. */
  source: 'transcript' | 'requested' | 'turn'
  requested: boolean
}

export type TaskWorkerHeartbeat = {
  /** Epoch seconds of the first bucket, bucket width in seconds. */
  start: number
  step: number
  /** Events per bucket; null = nobody could see that bucket (a gap, not idle). */
  counts: (number | null)[]
}

export type TaskWorkerStreamEntry = { t: number | null; kind: 'text' | 'tool'; text: string }

export type TaskWorkers = {
  task_number: number
  scan_failed: boolean
  workers: { pid: number; age_secs: number }[]
  inflight: boolean
  /** Older servers omit this; treat as unknown, not empty. */
  items?: TaskWorkerItem[]
  items_error?: string
  now?: number
}

/** Stop ONE worker from the panel. `job:<name>` stops just that detached
 *  job; `turn:*` is the whole-task Stop. */
export function stopTaskWorker(
  taskNumber: number | string,
  workerId: string,
): Promise<{ ok: boolean; kind?: string; error?: string }> {
  return request(`/tasks/${taskNumber}/workers/${encodeURIComponent(workerId)}/stop`, { method: 'POST' })
}

/** What's actually running this thread right now — the same process scan
 *  the Stop button kills. `scan_failed` means the scan itself couldn't run;
 *  never read that as "no workers". */
export function getTaskWorkers(taskNumber: number | string): Promise<TaskWorkers> {
  return request(`/tasks/${taskNumber}/workers`)
}

/** A ship (selfmod_ship.py) or promotion (neo_promote.py) job's verdict,
 *  parsed from the engine's own final JSON / REFUSED line. */
export type TaskWorkerShip = {
  kind: 'ship' | 'check' | 'promote'
  branch: string | null
  sha: string | null
  outcome: 'passed' | 'refused' | 'shipped' | 'already_shipped' | 'running' | 'failed' | null
  reason: string | null
  card: { task?: number; draft_id?: string | null } | null
  summary: string | null
}

/** One worker's drill-in: GET /api/tasks/<n>/workers/<id>.
 *  Every string is server-redacted (secrets and server paths). */
export type TaskWorkerDetail = {
  task_number: number
  item: TaskWorkerItem
  duration_secs: number | null
  exit: number | string | null
  command: string | null
  script: { name: string; lines: string[]; truncated: boolean } | null
  brief: { name: string; lines: string[]; truncated: boolean } | null
  progress: {
    headline: string | null
    stages: { label: string; state: string | null; note: string | null; done?: number; total?: number }[]
    done: boolean
    updated: number | null
  } | null
  liveness: {
    state?: 'running' | 'hung' | 'stopped' | 'finished' | 'unknown'
    alive?: boolean
    exit?: number | string | null
    done?: boolean
    running_secs?: number | null
    last_activity_secs?: number | null
  } | null
  log: string[]
  /** A `claude -p` job writes its log only when it ends. */
  log_empty_hint: boolean
  result: { name: string; markdown: string } | null
  files: { name: string; url: string; image: boolean; mtime: number }[]
  ship: TaskWorkerShip | null
  pane: { goal: string | null; device: string | null; site: string | null; summary: string | null } | null
  /** Every model the worker ran, most-used first (same as item.model). */
  model?: TaskWorkerModel | null
  /** What it is saying: assistant text and tool calls, newest last. */
  stream?: TaskWorkerStreamEntry[]
  /** transcript = stream holds entries; log = a bash job, its log IS the
   *  stream; none = Claude ran with no tagged session to read. */
  stream_kind?: 'transcript' | 'log' | 'none' | null
  now?: number
}

export function getTaskWorkerDetail(taskNumber: number | string, workerId: string): Promise<TaskWorkerDetail> {
  return request(`/tasks/${taskNumber}/workers/${encodeURIComponent(workerId)}`)
}

// ---------------------------------------------------------------------------
// Unified contacts engine — per-source lazy person lookup behind the contact
// card. One request per data source so a slow source never blocks the card.
// ---------------------------------------------------------------------------

export type ContactSource = {
  slug: string
  label: string
  connected: boolean
}

export type ContactLookupStatus = 'found' | 'none' | 'link' | 'pending' | 'disconnected' | 'error'

export type ContactLookup = {
  source: string
  status: ContactLookupStatus
  profile?: Record<string, string>
  url?: string | null
  error?: string
  /** The fast answer skipped a headless-browser resolver (Salesforce /
   *  LinkedIn); ask again with `{ deep: true }` after first paint. */
  deferred?: boolean
}

let sourcesPromise: Promise<ContactSource[]> | null = null

/** Which data sources exist + are connected. Cached for the page lifetime —
 *  connections change rarely; a hard reload picks up new ones. */
export function fetchContactSources(): Promise<ContactSource[]> {
  if (!sourcesPromise) {
    sourcesPromise = request<{ sources: ContactSource[] }>('/contacts/sources')
      .then(r => r.sources)
      .catch(err => {
        sourcesPromise = null // let a later open retry
        throw err
      })
  }
  return sourcesPromise
}

const lookupCache = new Map<string, Promise<ContactLookup>>()

/** Resolve one person in one source. Per-(source,email,name) memoized so
 *  reopening a card is instant and repeat opens don't hammer external APIs
 *  (the server caches too — this just avoids the round-trip). */
export function lookupContact(
  source: string,
  email: string,
  name: string,
  opts?: { deep?: boolean },
): Promise<ContactLookup> {
  const deep = !!opts?.deep
  const key = `${source}|${email.toLowerCase()}|${name.toLowerCase()}${deep ? '|deep' : ''}`
  const hit = lookupCache.get(key)
  if (hit) return hit
  const params = new URLSearchParams({ source, email, name })
  if (deep) params.set('deep', '1')
  const p = request<ContactLookup>(`/contacts/lookup?${params.toString()}`).catch(err => {
    lookupCache.delete(key) // errors retry on next open
    throw err
  })
  lookupCache.set(key, p)
  return p
}

// --- Workspace setup (super-admin) -----------------------------------------
//
// The org-level half of a connection: an integration needs its OAuth client
// (or API key) on disk before ANYONE can press Connect. Previously, this
// lived only on the legacy Jinja /integrations page, so the in-app Connect
// button bounced people out of the SPA into a different-looking page (the owner:
// "all css dies?"). These wrap the existing /api/setup endpoints so the React
// page can run the wizard inline.

export type SetupRecipe = {
  steps: string[]
  console_url?: string | null
  credential_file?: string | null
  credential_keys: string[]
  manifest: boolean
  fields?: SetupField[]
}

/** One field of an org setup form. `is_set` only says a value is saved. */
export type SetupField = {
  key: string
  label: string
  help: string
  secret: boolean
  is_set: boolean
}

export type SetupRow = {
  slug: string
  display_name: string
  kind: string
  identity_mode?: string
  category?: string
  has_recipe: boolean
  configured: boolean
  client_present?: boolean | null
  token_present?: boolean
  /** Every key the org needs is saved; `configured` is the sign-in half. */
  ready?: boolean
  missing?: string[]
  recipe?: SetupRecipe
}

export type SetupStatus = { origin: string; rows: SetupRow[] }

export function getSetupStatus(signal?: AbortSignal): Promise<SetupStatus> {
  return request<SetupStatus>('/setup/status', { signal })
}

export type SetupSaveResult = {
  ok: boolean
  written?: string
  notes?: string[]
  errors?: string[]
  next?: string
  /** The keys belong to another workspace than the one in use now. */
  other_workspace?: { from: string; to: string } | null
  workspace?: string
  bot?: string
  ready?: boolean
  /** What the app still needs after this save, by name. */
  missing?: string[]
}

/** Save an integration's ORG credential (OAuth client id/secret, API key).
 *  Values go straight to disk server-side; nothing is echoed back. */
export async function saveSetupCredentials(
  slug: string, fields: Record<string, string>, allowOtherWorkspace = false,
): Promise<SetupSaveResult> {
  try {
    return await request<SetupSaveResult>(`/setup/${encodeURIComponent(slug)}/credentials`, {
      method: 'POST',
      body: JSON.stringify(allowOtherWorkspace
        ? { ...fields, allow_other_workspace: true } : fields),
    })
  } catch (e) {
    // A refusal says which key is wrong and why; the caller shows that.
    const said = e instanceof ApiError ? e.payload as SetupSaveResult | undefined : undefined
    if (said && Array.isArray(said.errors)) return { ...said, ok: false }
    throw e
  }
}

/** Add an app that ships with Neo back after it was removed. */
export function restoreShippedApp(slug: string): Promise<{ ok: boolean; state: string }> {
  return request(`/setup/${encodeURIComponent(slug)}/restore`, { method: 'POST', body: '{}' })
}

/** Rendered app manifest (Slack today) to paste into the provider console. */
export function getSetupManifest(slug: string): Promise<{ manifest?: string; [k: string]: unknown }> {
  return request(`/setup/${encodeURIComponent(slug)}/manifest`, { method: 'POST', body: '{}' })
}

/* ── Neo's own updates (super-admin only) ─────────────────────────────────
 *
 *   GET  /api/selfmod/pending   — selfmod branches ahead of the deploy branch
 *   POST /api/selfmod/promote   — approve an exact commit and ship it
 *   GET  /api/selfmod/history   — what was approved, promoted, rolled back
 *
 * This is the UI half of the approval gate. The gate itself has existed
 * and worked — it refused correctly — but approving meant SSHing
 * to prod and running a command, so fixes sat unshipped for days (the owner:
 * "is this the last terminal code for me?").
 */

export type SelfmodCommit = {
  sha: string
  subject: string
  authorized_by: boolean
}

export type SelfmodBranch = {
  branch: string
  sha: string
  commits: SelfmodCommit[]
  approved: boolean
  /** Commits the deploy branch has that this branch lacks; 0 when it fast-forwards.
   *  Approving a behind branch merges the deploy branch into it first (or refuses on conflict). */
  behind?: number
  fast_forward?: boolean
  task_number?: number | null
  /** Death signals (see neo_promote.branch_signals). */
  last_commit_at?: number | null
  stale_files?: string[]
  already_landed?: boolean
  new_modules?: string[]
  /** A promotion of this branch is running RIGHT NOW (the open approval it is
   *  working from). Approving again ships nothing: the second run queues, then
   *  finds the branch merged and deleted. The button waits instead. */
  shipping?: { sha: string; approver: string; since: number } | null
}

export type SelfmodPromotion = {
  id: number
  branch: string
  sha: string
  approver: string
  status: 'asked' | 'approved' | 'promoted' | 'rolled_back' | 'refused'
    | 'retired' | 'superseded' | 'killed'
  detail: string | null
  prev_deploy_sha: string | null
  created_at: number
  decided_at: number | null
  /** What the promotion changed — its first real commit subject (server-derived). */
  title?: string | null
  /** The real commit subjects it carried, oldest first (server-derived, capped).
   *  Secondary detail under the branch name; absent on legacy/untitled rows. */
  commits?: string[] | null
  /** How many real commits it carried — may exceed `commits.length` (capped). */
  commit_count?: number | null
}

export async function listSelfmodPending(
  signal?: AbortSignal,
): Promise<{ deploy_branch: string; branches: SelfmodBranch[]
  staging?: { url: string } | null }> {
  return request('/selfmod/pending', { signal })
}

export async function listSelfmodHistory(
  signal?: AbortSignal,
): Promise<{ promotions: SelfmodPromotion[]; now: number
  resolve_asks?: Record<string, SelfmodResolveAsk> }> {
  return request('/selfmod/history', { signal })
}

/** Where the promotion gate runs its suites (Settings → Self-mod). */
export type SelfmodSuitesSettings = {
  /** The stored org setting: '' = unset (engine falls back to its env). */
  suites_on: '' | 'github' | 'local'
  /** What the next gate will actually do, setting + env resolved. */
  effective: string
  /** The box's ECHO_PROMOTE_SUITES_ON, '' when unset. */
  env: string
  github: {
    connected: boolean
    contexts: string[]
    last_run: {
      result: 'green' | 'red'
      ts: number | null
      commit: string
      branch: string | null
      duration_secs: number | null
      failed: string[]
    } | null
  }
}

export async function getSelfmodSettings(
  signal?: AbortSignal,
): Promise<SelfmodSuitesSettings> {
  return request('/selfmod/settings', { signal })
}

export async function setSelfmodSuitesOn(
  suitesOn: '' | 'github' | 'local',
): Promise<SelfmodSuitesSettings> {
  return request('/selfmod/settings', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ suites_on: suitesOn }),
  })
}

/** A super admin declares a waiting branch dead: deleted on origin, recorded. */
export async function retireSelfmod(
  branch: string, reason: string,
): Promise<{ ok?: boolean; error?: string; detail?: string }> {
  return request('/selfmod/retire', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ branch, reason }),
  })
}

/** GET /api/tasks/{n} 403 body when the thread exists but the viewer (an org
 *  member) isn't on it. Title only — nothing else about the
 *  thread — plus the viewer's own latest request for it, if any. */
export type TaskNoAccess = {
  error: 'task_no_access'
  task_number: number
  title: string
  request: ThreadAccessRequest | null
}

export type ThreadAccessRequest = {
  id: string
  status: 'pending' | 'denied'
  owner_name: string
}

/** The TaskNoAccess payload carried by a failed getTask, else null. */
export function taskNoAccessOf(e: unknown): TaskNoAccess | null {
  if (!(e instanceof ApiError) || e.status !== 403 || e.code !== 'task_no_access') return null
  const p = (e.payload ?? {}) as Partial<TaskNoAccess>
  return {
    error: 'task_no_access',
    task_number: Number(p.task_number ?? 0),
    title: typeof p.title === 'string' ? p.title : '',
    request: p.request && typeof p.request === 'object' ? p.request : null,
  }
}

/** "Request access" from the no-access screen: asks the thread's owner. No
 *  requesting task — the answer arrives on the bell. */
export async function requestThreadAccess(
  taskNumber: number | string,
): Promise<{ ok?: boolean; request_id?: string; status?: string; owner_name?: string
  owner?: string; duplicate?: boolean; already?: boolean }> {
  return request('/access-requests', {
    method: 'POST',
    body: JSON.stringify({ resource: 'thread', id: String(taskNumber) }),
  })
}

/** The resource owner's Approve / Deny on an access-request card. */
export async function decideAccessRequest(
  requestId: string, decision: 'approve' | 'deny', scope?: 'run' | 'standing',
  opts?: { reply?: string; items?: number[] },
): Promise<{ ok?: boolean; status?: string; scope?: string; error?: string; detail?: string
  item_status?: string[] }> {
  return request(`/access-requests/${encodeURIComponent(requestId)}/decide`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    // reply: relayed to the requesting task; items: indices to approve (the
    // rest are denied). Both optional.
    body: JSON.stringify({ decision, scope, ...(opts?.reply ? { reply: opts.reply } : {}),
      ...(opts?.items ? { items: opts.items } : {}) }),
  })
}

/** Hand a refused branch back to Neo, in the thread it came from. */
export async function resolveSelfmod(
  branch: string, reason: string,
): Promise<{ ok?: boolean; task_number?: number; error?: string; detail?: string
  /** The server already had this branch in flight; no new turn was posted. */
  already_asked?: boolean; asked_at?: number }> {
  return request('/selfmod/resolve', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ branch, reason }),
  })
}

/** Deploy a waiting selfmod branch to the connected staging server — try it
 *  before shipping it. Not an approval; prod still needs Approve & ship.
 *  Staging is a single slot: when a DIFFERENT branch is on the box the server
 *  answers 409 staging_occupied with the occupant, and the deploy only runs
 *  once the caller re-sends with takeOver (the "deploy anyway" confirm). */
export async function stageSelfmod(
  branch: string, sha: string, takeOver = false,
): Promise<{
  ok?: boolean; url?: string; error?: string; detail?: string
  occupant?: { branch?: string; requested_by?: string | null } | null
}> {
  return request('/selfmod/stage', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ branch, sha, take_over: takeOver }),
  })
}

export async function promoteSelfmod(
  branch: string, sha: string,
): Promise<{ ok?: boolean; approval_id?: number; error?: string; detail?: string }> {
  // `sha` is sent so the server can refuse (409 branch_moved) if the branch
  // advanced since this page rendered — an approval names a COMMIT, not a
  // branch, and approving something you haven't seen is the whole thing the
  // gate exists to prevent.
  return request('/selfmod/promote', {
    method: 'POST',
    body: JSON.stringify({ branch, sha }),
  })
}

export type SelfmodBatchResponse = {
  ok?: boolean
  /** Branches whose approval was recorded and are riding the batch runner. */
  accepted?: { branch: string; sha: string; approval_id?: number; caught_up_from?: string }[]
  /** Branches whose approval failed — with why. They did not sink the rest. */
  skipped?: { branch: string; error?: string; detail?: string }[]
  error?: string
  detail?: string
  note?: string
}

/** One tap, several branches (twelve cards, one click).
 *  Each branch still gets its own per-commit approval. The engine merges the
 *  ticked branches into ONE candidate, runs the tests once and restarts once;
 *  it falls back to shipping one at a time only when that combined run is red. */
export async function promoteSelfmodBatch(
  items: { branch: string; sha: string }[],
): Promise<SelfmodBatchResponse> {
  return request('/selfmod/promote_batch', {
    method: 'POST',
    body: JSON.stringify({ branches: items }),
  })
}

/** One ledger row from the promotion engine's audit log, verbatim — `reason`
 *  and `detail` are never truncated (the page exists to read them in full). */
export type SelfmodLedgerEvent = {
  event: string
  ts: number
  branch?: string
  reason?: string
  detail?: string
  approver?: string
  by?: string
  stage?: string
  sha?: string
  suite?: string
  contexts?: string[]
  failed?: string[]
  [key: string]: unknown
}

export type SelfmodGithubStatus = {
  context: string | null
  state: string | null
  /** The GitHub Actions run — the gate's verdict is one tap away. */
  target_url: string | null
  description?: string | null
}

/** Everything /settings/build/<branch> shows — one endpoint, so the page
 *  cannot drift from what the engine recorded. */
export type SelfmodBranchDetail = {
  branch: string
  deploy_branch: string
  /** The approval card's plain-language title, else the branch as a sentence. */
  title: string
  /** The conversation the change was asked in, when a card names it. */
  origin_task?: number | null
  /** The thread the branch was built/checked in. */
  task_number?: number | null
  /** An engine is promoting this branch RIGHT NOW (live /proc scan). */
  running: boolean
  pending:
    | (SelfmodBranch & {
        files: { status: string; path: string; from?: string }[]
        authorized_by_emails: string[]
      })
    | null
  events: SelfmodLedgerEvent[]
  attempts: SelfmodPromotion[]
  github: { sha: string; state: string | null; statuses: SelfmodGithubStatus[] } | null
  now: number
}

export async function getSelfmodBranch(
  branch: string, signal?: AbortSignal,
): Promise<SelfmodBranchDetail> {
  return request(`/selfmod/branch/${branch}`, { signal })
}

/** Halt an in-flight promotion. The server answers with what it could do at
 *  this stage: `aborted` (engine stopped), `cancelling_tests` (GitHub runs
 *  cancelled, engine stopped), or `finishing_step` (deploy/restart in
 *  progress — it stops at the next step instead of mid-restart). */
export async function stopSelfmod(
  branch: string,
): Promise<{ ok?: boolean; stage?: 'aborted' | 'cancelling_tests' | 'finishing_step'
  note?: string; at_event?: string | null; error?: string; detail?: string }> {
  return request(`/selfmod/stop/${branch}`, { method: 'POST' })
}

/* ------------------------------------------------------------------------- *
 * Change requests — the PRE-branch half of self-modification.
 * A non-super-admin asking Neo for a change to itself gets it FILED, not
 * built; these calls are how the requester views/edits/withdraws their own
 * requests and how a super admin reviews, declines, or hands one to Neo.
 * ------------------------------------------------------------------------- */

export type ChangeRequestStage =
  | 'filed' | 'building' | 'awaiting_approval' | 'done' | 'declined' | 'withdrawn'

export type ChangeRequest = {
  request_id: string
  requester_id: string
  summary: string
  details: string | null
  status: 'filed' | 'building' | 'done' | 'declined' | 'withdrawn' | string
  result: string | null
  created_at: number
  updated_at: number | null
  /** Server-derived lifecycle (routes/selfmod._settle). Distinguishes a request
   *  that is genuinely being worked from one whose branch is pushed and is only
   *  waiting for a super admin's tap — the same `building` row until recently. */
  stage?: ChangeRequestStage | string
  /** The selfmod branch this request was built on, when it reached one. */
  branch?: string | null
  /** The task thread where this request is being handled. */
  task_number?: number | null
  /** The conversation the request was FILED in — a web/email/Slack thread that
   *  always exists, so a row with no build thread yet is still one click from
   *  the place it was asked for. */
  origin_task?: number | null
}

export async function listChangeRequests(
  signal?: AbortSignal,
): Promise<{ requests: ChangeRequest[]; can_review: boolean }> {
  return request('/change-requests', { signal })
}

export async function editChangeRequest(
  rid: string, patch: { summary?: string; details?: string },
): Promise<{ ok?: boolean; request?: ChangeRequest; error?: string; detail?: string }> {
  return request(`/change-requests/${encodeURIComponent(rid)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  })
}

export async function withdrawChangeRequest(
  rid: string,
): Promise<{ ok?: boolean; error?: string; detail?: string }> {
  return request(`/change-requests/${encodeURIComponent(rid)}/withdraw`, { method: 'POST' })
}

export async function declineChangeRequest(
  rid: string, reason: string,
): Promise<{ ok?: boolean; error?: string; detail?: string }> {
  return request(`/change-requests/${encodeURIComponent(rid)}/decline`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ reason }),
  })
}

/** Super admin hands a filed request to Neo — Neo builds it on a selfmod
 *  branch in a fresh task and posts the approval card there. */
export async function buildChangeRequest(
  rid: string,
): Promise<{ ok?: boolean; task_number?: number; error?: string; detail?: string }> {
  return request(`/change-requests/${encodeURIComponent(rid)}/build`, { method: 'POST' })
}

// --- Reminders / scheduled work ---------------------------------------------
// The Scheduled tab on the task list: every live (pending or paused) reminder
// for the signed-in user, each carrying server-computed human labels so all
// surfaces describe a schedule identically.
export type Reminder = {
  id: number
  user_email: string
  task_number: number | null
  text: string
  next_at: number // epoch seconds
  tz: string
  repeat_rule: string | null // null = one-off
  status: 'pending' | 'paused'
  when: string // next-run label, zone-stamped ("Tue Oct 27, 9:00 AM PDT")
  schedule: string // the rule in words ("Monthly on the 27th at 9:00 AM")
  last_fired_at?: number | null
}

/** Neo's OWN schedules (E1): the business jobs this deployment runs —
 *  hourly triage, the email poll, meeting sync, the monitor — with how the
 *  last run went. Shown on the Scheduled tab above the reminders. */
export type ScheduledJob = {
  slug: string
  display_name: string
  schedule: string
  enabled: boolean
  state: 'ok' | 'error' | 'timeout' | 'stale' | 'never' | 'paused'
  last_run_at: number | null
  last_run: string | null
  last_status: string | null
  last_duration_ms: number | null
  last_error: string | null
  next_run_at: number | null
  origin: string | null
}
export async function getScheduledJobs(
  signal?: AbortSignal,
): Promise<{ jobs: ScheduledJob[]; runner: string }> {
  return request<{ jobs: ScheduledJob[]; runner: string }>('/scheduled-jobs', { signal })
}
export async function setScheduledJobEnabled(
  slug: string, enabled: boolean,
): Promise<{ ok: boolean; job: ScheduledJob | null }> {
  return request(`/scheduled-jobs/${encodeURIComponent(slug)}/enabled`, {
    method: 'POST', body: JSON.stringify({ enabled }),
  })
}
/** E4.1 — which model each of Neo's purposes runs on, and what it cost. */
export type ModelRouteRow = {
  slug: string
  label: string
  tier: 'fast' | 'standard' | 'deep'
  where: string
  /** The effective model id right now. */
  model: string
  /** Why: a super-admin route, an env pin on the box, or the tier default. */
  source: 'route' | 'env' | 'default'
  /** The retired id this route was pinned to before it moved to ``model``. */
  upgraded_from?: string
}
export type ModelSpendRow = {
  key: string
  calls: number
  usd: number
  unpriced_calls: number
  input_tokens: number
  output_tokens: number
}
export type ModelSpend = {
  days: number
  calls: number
  usd: number
  unpriced_calls: number
  input_tokens: number
  output_tokens: number
  by_engine: ModelSpendRow[]
  by_model: ModelSpendRow[]
  by_purpose: ModelSpendRow[]
}
export async function getModelRoutes(
  signal?: AbortSignal,
): Promise<{ purposes: ModelRouteRow[]; options: ModelOption[]; enabled: boolean }> {
  return request('/model-routes', { signal })
}
/** Pin a purpose to a model id, or clear it with model = ''. Super admin. */
export async function setModelRoute(
  purpose: string, model: string,
): Promise<{ ok: boolean; purpose: ModelRouteRow }> {
  return request(`/model-routes/${encodeURIComponent(purpose)}`, {
    method: 'PUT', body: JSON.stringify({ model }),
  })
}
export async function getModelSpend(days = 7, signal?: AbortSignal): Promise<ModelSpend> {
  return request(`/model-spend?days=${days}`, { signal })
}
export async function getReminders(
  signal?: AbortSignal,
): Promise<{ reminders: Reminder[]; timezone: string }> {
  return request<{ reminders: Reminder[]; timezone: string }>('/reminders', { signal })
}

export type ReminderPatch = {
  text?: string
  /** Naive local wall-clock ISO ("2026-10-27T09:00:00") read in the reminder's tz. */
  when_local?: string
  tz?: string
  /** Present-and-null makes it a one-off; absent leaves the rule alone. */
  repeat?: string | null
  paused?: boolean
}

export async function updateReminder(
  id: number,
  patch: ReminderPatch,
): Promise<{ ok: boolean; reminder: Reminder }> {
  return request<{ ok: boolean; reminder: Reminder }>(`/reminders/${id}`, {
    method: 'PATCH',
    body: JSON.stringify(patch),
  })
}

export async function cancelReminder(id: number): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>(`/reminders/${id}`, { method: 'DELETE' })
}

// --- Vault (Settings → Vault password manager) -----------------------------
// Redacted rows for the list; plaintext ONLY via revealVaultEntry, which the
// server sends straight to this (owner-authenticated) browser and never
// caches. See neo/web/routes/vault.py.

export type VaultKind = 'login' | 'card' | 'note'

export type VaultEntry = {
  id: string
  label: string
  kind: VaultKind
  owner?: string
  created_at?: number | null
  updated_at?: number | null
  // login
  url?: string
  /** Extra sites this login is used on (origins only). */
  urls?: string[]
  username?: string
  has_password?: boolean
  has_totp?: boolean
  /** A login can carry notes too (imported or added from Details). */
  has_note?: boolean
  // card
  brand?: string
  last4?: string
  exp_month?: string
  exp_year?: string
  cardholder?: string
  billing_zip?: string
  has_cvv?: boolean
  // note
  has_value?: boolean
  /** Someone else's entry shared with you: read-only here. */
  shared?: boolean
  /** The owner who shared it. */
  shared_by?: string
}

/** Full plaintext entry — exists only inside the reveal flow, never stored. */
export type VaultSecrets = {
  password?: string
  totp_secret?: string
  card_number?: string
  cvv?: string
  note?: string
} & VaultEntry

/** Create/edit payload. On edit, '' on a secret field means "keep what's
 *  stored"; explicit null clears it (mirrors the server contract). */
export type VaultEntryPatch = Partial<Record<
  | 'label' | 'url' | 'username' | 'password' | 'totp_secret'
  | 'card_number' | 'brand' | 'exp_month' | 'exp_year' | 'cvv'
  | 'cardholder' | 'billing_zip' | 'note',
  string | null
>>

export async function listVault(
  signal?: AbortSignal,
): Promise<{ provisioned: boolean; entries: VaultEntry[]; setup_command?: string }> {
  return request('/vault', { signal })
}

export async function createVaultEntry(
  kind: VaultKind,
  fields: VaultEntryPatch,
): Promise<{ ok: boolean; entry: VaultEntry }> {
  return request('/vault', { method: 'POST', body: JSON.stringify({ kind, ...fields }) })
}

export async function updateVaultEntry(
  id: string,
  patch: VaultEntryPatch,
): Promise<{ ok: boolean; entry: VaultEntry }> {
  return request(`/vault/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify(patch),
  })
}

export async function deleteVaultEntry(id: string): Promise<{ ok: boolean }> {
  return request(`/vault/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

/** "Use <entry> on <host> from now on": remember another site for one of
 *  the requester's OWN logins. The server keeps the origin only, never a
 *  duplicate host, and answers with the redacted entry. */
export async function addVaultSite(
  id: string,
  url: string,
): Promise<{ ok: boolean; added: boolean; entry: VaultEntry }> {
  return request(`/vault/${encodeURIComponent(id)}/sites`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ url }),
  })
}

export async function revealVaultEntry(
  id: string,
): Promise<{ ok: boolean; entry: VaultSecrets }> {
  return request(`/vault/${encodeURIComponent(id)}/reveal`, { method: 'POST' })
}

/** Pane Pilot: the server signs in with this vault
 *  entry on its own (username, password, authenticator code, "Stay signed
 *  in?") — no secret comes to the browser. Progress streams over the pane
 *  socket as `signin_result`; the reply is the run's result (no secrets). */
export type PanePilotResult = {
  ok: boolean
  summary?: string
  needs_human?: string | null
  final_url?: string
  elapsed_s?: number
  steps?: { n: number; stage: string; t: number }[]
  error?: string
}

/** What the thread header's Browser button shows: GET
 *  /api/browser-pane/<task>/badge — a pure read the header polls. `session`
 *  is true while there is a live or parked pane, a thread-owned tab, or a
 *  background pilot run; `state` says who has it. */
export type PaneBadge = {
  ok?: boolean
  session: boolean
  state?: 'needs_you' | 'neo' | 'you' | 'idle'
  url?: string
  platform?: string
  runtime?: string | null
  device?: string | null
  /** The thread tab a worker is driving (else the thread's current tab):
   *  the header button opens exactly this one. */
  tab?: string | null
  pilot_run?: { id?: string; state?: string; needs_human?: string | null }
}

export async function getPaneBadge(task: number, signal?: AbortSignal): Promise<PaneBadge> {
  return request(`/browser-pane/${task}/badge`, { signal })
}

export async function runPanePilot(
  task: number,
  body: { vault_entry_id?: string; goal?: string; platform?: string },
): Promise<PanePilotResult> {
  return request(`/browser-pane/${task}/pilot`, {
    method: 'POST',
    body: JSON.stringify({ goal: 'Sign in', ...body, from_pane: true }),
  })
}

/** Live authenticator readout: the current ephemeral 6-digit code for a
 *  login entry whose owner stored a TOTP seed — the server computes it,
 *  the seed never reaches the browser. `expires_in` is seconds until the
 *  code rolls (refetch then). */
/** Who an entry is shared with (owner-only GET /api/vault/{id}/shares). */
export type VaultShares = {
  people: { email: string; shared_by?: string | null; created_at?: number | null }[]
  groups: { id: number; name: string; member_count?: number; shared_by?: string | null }[]
}
export type VaultShareTarget = { email: string } | { group_id: number }

export async function getVaultShares(id: string, signal?: AbortSignal): Promise<VaultShares> {
  return request(`/vault/${encodeURIComponent(id)}/shares`, { signal })
}

/** Share with one org member or one org group. Owner only; guests and
 *  emails with no account are refused (400 with the reason). */
export async function shareVaultEntry(id: string, target: VaultShareTarget): Promise<VaultShares> {
  return request(`/vault/${encodeURIComponent(id)}/share`, {
    method: 'POST', body: JSON.stringify(target),
  })
}

export async function unshareVaultEntry(id: string, target: VaultShareTarget): Promise<VaultShares> {
  return request(`/vault/${encodeURIComponent(id)}/share`, {
    method: 'DELETE', body: JSON.stringify(target),
  })
}

export type VaultOtp = { ok: boolean; code: string; period: number; expires_in: number }

export async function fetchVaultOtp(id: string, signal?: AbortSignal): Promise<VaultOtp> {
  return request(`/vault/${encodeURIComponent(id)}/otp`, { signal })
}

/* ----------------------------- Notifications ------------------------------ */
// The bell. GET lists newest-first + the unread count for the
// badge; POST marks rows read (specific ids, or ALL when ids is omitted).
// Channel/event ON-OFF preferences live on UserSettings (notify_channels /
// notify_events above), not here.

/** The bell rings for exactly these: a card waiting on your
 *  tap, a reminder YOU asked for, a thread blocked on your decision, an
 *  @mention, and a request another person's agent filed for you. Anything else is history, not signal. Mirrors
 *  neo/core/notify_user.py SIGNAL_KINDS. */
export const NOTIFICATION_KINDS = ['approval', 'reminder', 'blocked', 'mention', 'request'] as const
export type NotificationKind = typeof NOTIFICATION_KINDS[number] | string

export type NotificationRow = {
  id: number
  user_email: string
  kind: NotificationKind
  title: string
  body: string
  url: string
  task_number: number | null
  /** Other channels this same notification also went out on (email/slack),
   *  for the small chip row — display only. */
  channels: string[]
  created_at: number
  /** Epoch seconds, or null/undefined while unread. */
  read_at: number | null
  /** What this row is about (card:<id>, reminder:<id>, blocked:<task>) —
   *  the key a re-notify updates instead of stacking a duplicate. */
  ref?: string | null
  /** Set when the thing it was about is done: the email sent, the card
   *  dismissed, the promotion shipped, the blocker answered. */
  resolved_at?: number | null
  /** sent | dismissed | shipped | answered | seen | stale | superseded | … */
  resolved_reason?: string | null
}

export type NotificationQuery = {
  /** Only these kinds (default: every signal kind). */
  kinds?: string[]
  /** unread = open and not yet read (the server default — a read row drops
   *  out of the list), open = still waiting on you, closed = done,
   *  all = the whole history. */
  state?: 'unread' | 'open' | 'closed' | 'all'
  order?: 'newest' | 'oldest'
}

export function getNotifications(
  limit = 30,
  signal?: AbortSignal,
  query: NotificationQuery = {},
): Promise<{ notifications: NotificationRow[]; unread_count: number }> {
  const qs = new URLSearchParams({ limit: String(limit) })
  if (query.kinds?.length) qs.set('kind', query.kinds.join(','))
  if (query.state) qs.set('state', query.state)
  if (query.order) qs.set('order', query.order)
  return request(`/notifications?${qs.toString()}`, { signal })
}

/** Open cards in every thread the requester OWNS (never shared threads),
 *  for hands-free "what's waiting on me everywhere". `cards` are projected
 *  thread messages, the same shape the thread itself renders. */
export function getVoiceOpenCards(
  signal?: AbortSignal,
): Promise<{ tasks: { task_number: number; title: string; cards: Msg[] }[] }> {
  return request('/voice/open-cards', { signal })
}

/** Mark specific ids read, or omit `ids` to mark everything read. */
export function markNotificationsRead(
  ids?: number[],
): Promise<{ ok: boolean; marked: number; closed?: number }> {
  return request('/notifications/read', {
    method: 'POST',
    body: JSON.stringify(ids ? { ids } : {}),
  })
}

/** Live per-user reachability for each delivery channel — used to grey out
 *  a Settings toggle that wouldn't actually do anything (e.g. Slack when
 *  this user has no Slack identity linked). NOT the user's on/off
 *  preference; that's notify_channels on UserSettings. */
export function getNotificationChannels(
  signal?: AbortSignal,
): Promise<{ channels: Record<string, boolean> }> {
  return request('/notifications/channels', { signal })
}


// ---------------------------------------------------------------------------
// Neo updates (every instance) + the publisher's fleet/invites (only when the
// org setting publisher_enabled is on — those routes 404 otherwise).
// ---------------------------------------------------------------------------

export type NeoUpdateSettings = {
  update_mode: 'auto' | 'manual'
  update_channel: 'stable' | 'beta'
  update_window: string
  share_usage_stats: boolean
  /** Settings > Updates > "Let Neo change itself" (super admins only). */
  allow_neo_mods: boolean
  /** Neo's open-source repository, owner/name. Empty = suggesting is off. */
  upstream_repo?: string
}
export type NeoLocalChange = { sha: string; name: string }
export type NeoSuggestion = {
  sha: string
  title: string
  files: string[]
  patch: string
  /** Private things the change would make public; must be empty to suggest it. */
  findings: { file: string; line: number; what: string; text: string }[]
  upstream_repo: string
}
export type NeoUpdateHistoryRow = {
  version?: string | null
  at?: number | string | null
  result?: string | null
  rolled_back?: boolean
  error?: string | null
}
export type NeoUpdateStatus = {
  current_version?: string | null
  channel?: string | null
  state?: string | null
  last_check_at?: number | string | null
  last_result?: { ok?: boolean; version?: string | null; at?: number | string | null; error?: string | null } | null
  history?: NeoUpdateHistoryRow[]
  progress?: NeoInstallProgress | null
  /** Build number -> public name ("3.7") of the versions named here (absent on older updaters). */
  release_names?: Record<string, string>
  /** What an update could not bring up to date for the service apps. */
  app_units_problem?: string | null
}
/** The updater's live step record (absent on older updaters). */
export type NeoInstallProgress = {
  active: boolean
  started_at?: string | null
  step?: string | null
  label?: string | null
  index?: number
  total?: number
  steps?: string[]
  step_started_at?: string | null
  from_version?: string | null
  to_version?: string | null
  result?: 'success' | 'rolled_back' | 'failed' | 'paused' | 'up-to-date'
  ok?: boolean
  finished_at?: string | null
  duration_s?: number | null
  failed_step?: string | null
  failed_label?: string | null
  reason?: string | null
  rolled_back_to?: string | null
}
export type NeoOsPatchProblem = { code: string; text: string }
export type NeoOsPatch = {
  supported: boolean
  reason?: string
  checked_at?: string
  security_pending?: number | null
  security_packages?: string[]
  security_pending_since?: string | null
  upgradable?: number
  auto_updates?: { on: boolean; update_lists: boolean; unattended_upgrade: boolean; timer_enabled: boolean | null }
  last_run?: { at: string | null; result: string | null; exit_status: string | null }
  lists_refreshed_at?: string | null
  reboot_required?: boolean
  reboot_required_since?: string | null
  reboot_packages?: string[]
  problems?: NeoOsPatchProblem[]
  errors?: string[]
  can_apply?: boolean
  can_reboot?: boolean
  root_lane?: 'updater' | 'os_lane' | null
  manual_commands?: { install_lane: string; apply: string; reboot: string }
  last_reboot?: {
    state: string; by?: string; at?: string; ok?: boolean; error?: string
    inferred?: boolean; booted_at?: string; back_online_at?: string; offline_s?: number
  }
  last_apply?: {
    state: string; by?: string; started_at?: string; finished_at?: string; ok?: boolean; error?: string
    installed?: string[]; requested_at?: string; package_count?: number; duration_s?: number; reason?: string
  }
  server?: { boot_at: string | null; uptime_s: number | null; now?: string | null }
  schedule?: NeoOsSchedule
}
export type NeoOsDaily = { enabled: boolean; time: string; tz: string; auto_restart: boolean; by?: string }
export type NeoOsSchedule = {
  once: { at: number; restart: boolean; by?: string } | null
  daily: NeoOsDaily | null
  next_daily_at: number | null
  last_fired: { kind: string; at: number; action?: string | null; why?: string } | null
  last_error: { at: number; action: string; error: string } | null
}
export type NeoTurnFirewall = {
  on: boolean; by_admin?: boolean; why?: string; at?: number; accounts?: number
  neo_ports?: number[]; own_ports?: [number, number]; refused_ports?: number[]
  allowed?: string[]; problems?: string[]
}
export type NeoUpdates = {
  turn_firewall?: NeoTurnFirewall
  documents?: { on: boolean; why?: string | null }
  os_patch?: NeoOsPatch
  current: { version: string | null; release_name?: string | null; source_sha: string | null; channel: string | null; from: string }
  settings: NeoUpdateSettings
  status: NeoUpdateStatus | null
  pending_request: { action: string; requested_by: string; requested_at: number } | null
  installed_via_neo: boolean
  /** An update feed is set up, with an invite or without. */
  has_feed?: boolean
  client: { enrolled: boolean; instance_id?: string | null; channel?: string | null; feed_url?: string | null }
  publisher_enabled: boolean
  share_explainer: { summary: string; fields: { name: string; example: string }[]; off: string }
}
export type NeoCheckResult = {
  channel: string; latest: string | null; current: string | null
  available: boolean; changelog: string | null; signed: boolean
  latest_name?: string | null; current_name?: string | null
}
export async function getNeoUpdates(signal?: AbortSignal): Promise<NeoUpdates> {
  return request('/neo/updates', { signal })
}
export async function putNeoUpdateSettings(
  patch: Partial<NeoUpdateSettings>,
): Promise<{ ok: boolean; settings: NeoUpdateSettings }> {
  return request('/neo/updates/settings', { method: 'PUT', body: JSON.stringify(patch) })
}
export async function getNeoLocalChanges(): Promise<{ mods: NeoLocalChange[]; upstream_repo: string }> {
  return request('/neo/updates/mods')
}
export async function getNeoSuggestion(sha: string): Promise<NeoSuggestion> {
  return request(`/neo/updates/mods/${encodeURIComponent(sha)}/suggestion`)
}
export async function checkNeoUpdates(): Promise<NeoCheckResult> {
  return request('/neo/updates/check', { method: 'POST', body: '{}' })
}
export async function installNeoUpdate(): Promise<{ ok: boolean; queued: { requested_at: number } }> {
  return request('/neo/updates/install', { method: 'POST', body: '{}' })
}
/** Queue an install of pending Ubuntu security updates (root updater runs it). */
export async function applyNeoOsSecurity(): Promise<{ ok: boolean; queued: { requested_at: number } }> {
  return request('/neo/updates/os-security', { method: 'POST', body: '{}' })
}

export function putNeoOsSchedule(body: {
  once?: { at: number; restart: boolean } | null
  daily?: { enabled: boolean; time: string; tz: string; auto_restart: boolean } | null
}): Promise<{ ok: boolean; schedule: NeoOsSchedule }> {
  return request('/neo/updates/os-schedule', { method: 'PUT', body: JSON.stringify(body) })
}
export function rebootNeoServer(): Promise<{ ok: boolean; queued?: unknown }> {
  return request('/neo/updates/reboot', { method: 'POST', body: JSON.stringify({ confirm: 'restart' }) })
}

export type NeoInvite = {
  id: number; channel: string; created_by: string; created_at: number
  expires_at: number; redeemed_at: number | null; instance_id: string | null
  /** Set for an email-bound invite (redeemed by typing this address; no code). */
  email?: string | null
  revoked: number | boolean; status: 'open' | 'redeemed' | 'expired' | 'revoked'
}
export type NeoSharingInstance = {
  instance_id: string; channel: string; created_at: number; last_seen: number | null
  version: string | null; health: string | null; last_update_result: string | null
  revoked: number | boolean
}
export type NeoFleet = {
  sharing: NeoSharingInstance[]
  not_sharing_count: number
  revoked_count: number
  total: number
  installations: { instance_id: string; channel: string; created_at: number; revoked: number | boolean }[]
}
/** Invite lifetimes the server accepts (hours). Default 7 days. */
export const NEO_INVITE_TTL_HOURS = [24, 168, 336] as const
export type NeoInviteTtlHours = (typeof NEO_INVITE_TTL_HOURS)[number]
/** A code invite, or with `email` an email-bound one: the new admin types only
 *  that address in the one-liner, and `code` comes back null. */
export async function createNeoInvite(
  channel: string,
  ttlHours: NeoInviteTtlHours = 168,
  email = '',
): Promise<{
  id: number; code: string | null; email: string | null; channel: string
  expires_at: number; install_command: string | null
}> {
  const body: Record<string, unknown> = { channel, ttl_hours: ttlHours }
  if (email.trim()) body.email = email.trim()
  return request('/neo/feed/admin/invites', { method: 'POST', body: JSON.stringify(body) })
}
export async function listNeoInvites(signal?: AbortSignal): Promise<{ invites: NeoInvite[] }> {
  return request('/neo/feed/admin/invites', { signal })
}
export async function revokeNeoInvite(id: number): Promise<{ ok: boolean }> {
  return request(`/neo/feed/admin/invites/${id}/revoke`, { method: 'POST', body: '{}' })
}
export async function listNeoInstallations(signal?: AbortSignal): Promise<NeoFleet> {
  return request('/neo/feed/admin/installations', { signal })
}
export type NeoReleaseChannel = {
  version: string | null; release_name?: string | null; sha256: string | null; published_at: string | number | null
  url: string | null; min_upgrade_from: string | null; publisher_key: string | null
  source_sha: string | null
  /** Where source_sha came from: the pointer, the build manifest, or the job. */
  source_sha_from?: 'pointer' | 'manifest' | 'job' | null
} | null
/** The commit this Neo is running (deploy checkout HEAD). */
export type NeoLiveCommit = {
  sha: string; subject: string; committed_at: string | null; branch: string | null
  in_channels: string[]; in_artifacts: string[]
}
export type NeoReleaseChange = {
  sha: string; title: string; branch: string | null; at: string | null
  merge: boolean; commits: number; approver: string | null
}
export type NeoSinceBeta = {
  base: string | null; count: number | null; items: NeoReleaseChange[]; truncated: boolean
  unknown_base?: boolean
}
export type NeoReleaseJob = {
  id: string; action: string; sha?: string | null; version?: string | null; by?: string | null
  /** How it was started: "browser" or "neo task <N>" (absent on old jobs). */
  via?: string | null
  state: string; error?: string | null; rc?: number | null
  /** ISO UTC strings from the server (epoch seconds in older payloads). */
  queued_at?: number; created_at?: string | null
  started_at?: number | string | null; finished_at?: number | string | null
  duration_s?: number | null
  result?: unknown
  /** Short one-line reason for the timeline row (failed/refused only). */
  error_summary?: string | null
  /** Leak-check report file name (no path). */
  report?: string
  /** did_not_start | stopped: the server judged a queued/running job dead. */
  stuck?: string
  /** True for the newest job of its action. */
  current?: boolean
  /** A failure a later successful job of the same action fixed. */
  superseded?: boolean
  superseded_by?: { job: string; version?: string | null; finished_at?: string | null } | null
  /** One plain sentence for a failed/refused job (server-written). */
  summary?: string
  /** Leak-gate refusals: which shipped files carried org data, and how much. */
  blocked_files?: { file: string; hits: number }[]
  /** Publish / desktop-update jobs: how this server's own desktop download
   *  was updated (state queued|already_running|updated|skipped|failed). */
  desktop_local?: { state: string; from?: string | null; to?: string | null; reason?: string; error?: string } | null
  /** One plain sentence for desktop_local (server-written). */
  desktop_summary?: string | null
}
/** The desktop app this server itself serves vs the one stable ships. */
export type NeoDesktopStatus = {
  served: string | null; stable: string | null; stable_release?: string | null
  differs: boolean; update_available: boolean
  last_sync?: NeoReleaseJob | null
}
export type NeoReleases = {
  gates: { publisher_enabled: boolean; signing_key_present: boolean; signing_key_label: string; ready: boolean }
  channels: { beta: NeoReleaseChannel; stable: NeoReleaseChannel }
  history: { beta: Record<string, unknown>[]; stable: Record<string, unknown>[] }
  artifacts: { version: string; release_name?: string | null; source_sha: string | null; built_at: string | number | null; leakcheck: number | null }[]
  /** The emitted one-line installer (install.sh): what an admin reads out
   *  to whoever runs it. ``consistent`` is false if the file was edited. */
  bootstrap?: {
    present: boolean; sha256?: string; fingerprint?: string | null; feed_url?: string | null
    emitted_at?: number | null; consistent?: boolean; install_command?: string | null
  }
  jobs: NeoReleaseJob[]
  /** Absent from older servers; null when git could not be read. */
  live?: NeoLiveCommit | null
  since_beta?: NeoSinceBeta | null
  beta_up_to_date?: boolean
  /** e.g. https://github.com/<owner>/<repo>/commit/ (null off GitHub). */
  commit_url_base?: string | null
  /** Absent from older servers. */
  desktop?: NeoDesktopStatus | null
}
export async function getNeoReleases(signal?: AbortSignal): Promise<NeoReleases> {
  return request('/neo/releases', { signal })
}
export async function cutNeoBeta(sha: string): Promise<{ job: string; state: string }> {
  return request('/neo/releases/cut-beta', { method: 'POST', body: JSON.stringify({ sha }) })
}
export async function publishNeoStable(version: string): Promise<{ job: string; state: string }> {
  return request('/neo/releases/publish-stable', { method: 'POST', body: JSON.stringify({ version }) })
}
/** Update the desktop app this server serves to the one in stable (super admin). */
export async function syncNeoDesktop(): Promise<{ job: string; state: string }> {
  return request('/neo/releases/sync-desktop', { method: 'POST', body: '{}' })
}
// Settings > Releases > Schedule: the release train (super admin).
export type NeoReleaseCadence = 'off' | 'daily' | 'weekly' | 'monthly' | 'quarterly'
export type NeoReleaseSoak = '0' | '4' | '24' | '72' | 'beta_only'
export type NeoAutoReleaseEvent = { at: number; kind: string; detail: string; job?: string; version?: string }
export type NeoAutoRelease = {
  cadence: NeoReleaseCadence; hour: number; tz: string; soak: NeoReleaseSoak | string; by: string
  /** ISO with offset, in ``tz``; null while off. */
  next_at: string | null
  pending: { job: string; sha: string; slot: string; version?: string; beta_at?: number } | null
  last: NeoAutoReleaseEvent | null
  events: NeoAutoReleaseEvent[]
}
export async function getNeoAutoRelease(signal?: AbortSignal): Promise<{ schedule: NeoAutoRelease }> {
  return request('/neo/releases/auto', { signal })
}
export async function putNeoAutoRelease(body: {
  cadence: NeoReleaseCadence; hour?: number; soak_hours?: NeoReleaseSoak; tz?: string
}): Promise<{ schedule: NeoAutoRelease }> {
  return request('/neo/releases/auto', { method: 'POST', body: JSON.stringify(body) })
}
// Settings > Releases > Signing key (super admin + publisher only; 404 otherwise).
// Public material only: the private key never leaves the server except inside
// the passphrase-encrypted backup, which comes back as a Blob to save.
export type NeoSigningKey = {
  fingerprint: string; public_key: string; status: 'active' | 'next' | 'retired'
  created_at: number | null; created_by: string | null; retired_at?: number | null
  backup_downloaded_at?: number | null; backup_downloaded_by?: string | null
}
export type NeoSigningKeyState = {
  key: {
    vault_provisioned: boolean; label: string; error: string | null
    active: NeoSigningKey | null; next: NeoSigningKey | null; retired: NeoSigningKey[]
  }
  audit: { ts: number; action: string; by: string; fingerprint?: string; retired?: string }[]
}
export async function getNeoSigningKey(signal?: AbortSignal): Promise<NeoSigningKeyState> {
  return request('/neo/releases/key', { signal })
}
export type NeoSigningKeyAction = 'generate' | 'rotate/start' | 'rotate/finish' | 'rotate/cancel'
export async function neoSigningKeyAction(action: NeoSigningKeyAction): Promise<NeoSigningKeyState> {
  return request(`/neo/releases/key/${action}`, { method: 'POST', body: '{}' })
}
export function neoPublicKeyUrl(which: 'active' | 'next' = 'active'): string {
  return `${API_BASE}/neo/releases/key/public?which=${which}`
}
export async function downloadNeoKeyBackup(
  passphrase: string, which: 'active' | 'next' = 'active', confirmAgain = false,
): Promise<Blob> {
  let res: Response
  try {
    res = await fetch(`${API_BASE}/neo/releases/key/backup`, {
      method: 'POST', credentials: 'include', cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ passphrase, which, confirm_again: confirmAgain }),
    })
  } catch {
    throw new ApiError(0, UNREACHABLE_COPY, undefined, 'network_error')
  }
  if (!res.ok) {
    let payload: Record<string, unknown> | undefined
    try { payload = await res.json() } catch { /* non-JSON */ }
    const code = typeof payload?.error === 'string' ? payload.error : ''
    const detail = typeof payload?.detail === 'string' ? payload.detail : ''
    throw new ApiError(res.status, errorMessage(res.status, code, detail), payload, code || undefined)
  }
  return res.blob()
}
export async function revokeNeoInstallation(
  instanceId: string, revoked = true,
): Promise<{ ok: boolean }> {
  return request(`/neo/feed/admin/installations/${encodeURIComponent(instanceId)}/revoke`, {
    method: 'POST', body: JSON.stringify({ revoked }),
  })
}

// ---------------------------------------------------------------------------
// Phone numbers that sign YOU in when you call (PSTN auth slice 2): register
// one of your own numbers, prove it with a code we CALL you with (or text —
// SMS is undeliverable to US mobiles until 10DLC). /api/phone/* acts on
// the session requester only (neo/web/routes/phone.py).
// ---------------------------------------------------------------------------
export function listMyPhoneNumbers(signal?: AbortSignal): Promise<{ numbers: PhoneNumberRow[] }> {
  return request('/phone/numbers', { signal })
}

export function registerMyPhoneNumber(number: string, channel?: VerifyChannel): Promise<{
  ok: boolean; number: string; verified: boolean; sent: boolean; channel?: VerifyChannel
  numbers: PhoneNumberRow[]
}> {
  return request('/phone/register', {
    method: 'POST', body: JSON.stringify(channel ? { number, channel } : { number }),
  })
}

export function verifyMyPhoneNumber(number: string, code: string): Promise<{
  ok: boolean; number: string; numbers: PhoneNumberRow[]
}> {
  return request('/phone/verify', { method: 'POST', body: JSON.stringify({ number, code }) })
}

export function removeMyPhoneNumber(number: string): Promise<{ ok: boolean; numbers: PhoneNumberRow[] }> {
  return request(`/phone/numbers/${encodeURIComponent(number)}`, { method: 'DELETE' })
}

/** THE viewer's "Ask Neo" thread for an app. The app page's
 *  docked panel and the Home card's Ask Neo button both call this, so they
 *  always land in the same thread: the first call mints it, every later one
 *  returns it. Anyone who can see the app may ask. */
export type AppAskThread = { ok: true; slug: string; task_number: number; created: boolean; url: string }

export async function askNeoAboutApp(slug: string): Promise<AppAskThread> {
  return request<AppAskThread>(`/org/apps/${encodeURIComponent(slug)}/ask`, {
    method: 'POST',
  })
}

/* ------------------------ Auto-ship ------------------------- */

/** Instance switch + batch thresholds + THIS super admin's own toggle. */
export type AutoShipState = {
  enabled: boolean
  batch: string
  wait_mins: string
  max_load: string
  mine: boolean
  options: { batch: string[]; wait_mins: string[]; max_load: string[] }
  /** Present only when the server had a recent queue read cached; otherwise
   *  ``queue_pending`` is set and the panel loads it from getAutoShipQueue. */
  queue?: AutoShipQueue | null
  queue_pending?: boolean
}

export type AutoShipQueue = {
  waiting: number
  oldest_since: number | null
  cards?: AutoShipQueueCard[]
}

export type AutoShipQueueCard = {
  branch: string
  task_number: number
  since: number
  state: 'waiting' | 'held' | 'refused' | 'stuck'
  hold: AutoShipHold | null
}

export async function getAutoShip(signal?: AbortSignal): Promise<AutoShipState> {
  return request('/selfmod/auto_ship', { signal })
}

/** The slow half (live engine status + catch-up probe per card), loaded
 *  after the switches render. ``null`` = the server could not read it. */
export async function getAutoShipQueue(
  signal?: AbortSignal, fresh = false,
): Promise<{ queue: AutoShipQueue | null }> {
  return request(`/selfmod/auto_ship/queue${fresh ? '?fresh=1' : ''}`, { signal })
}

export async function setAutoShip(
  patch: Partial<Pick<AutoShipState, 'enabled' | 'batch' | 'wait_mins' | 'max_load' | 'mine'>>,
): Promise<AutoShipState> {
  return request('/selfmod/auto_ship', {
    method: 'POST',
    body: JSON.stringify(patch),
  })
}

/** Phoenix health (fitness) for a thread — the Phoenix button's tooltip/glow,
 *  plus lineage links both ways. See neo/web/phoenix.py for the formula. */
export interface PhoenixMoment {
  message_id: number | null
  quote: string
  emotion: string
  root_cause?: string
  resolution?: string
  why?: string
}
export interface PhoenixLink { task_number: number; generation: number; mode: string; created_at: number }
export interface PhoenixHealth {
  score: number
  poor: boolean
  reasons: string[]
  successor: PhoenixLink | null
  parent: PhoenixLink | null
  can_phoenix: boolean
  postmortem?: {
    upset?: PhoenixMoment[]
    liked?: PhoenixMoment[]
    keep_doing?: string[]
    dont?: string[]
    first_work_item?: string
  }
}
export function getPhoenixHealth(taskNumber: number | string): Promise<PhoenixHealth> {
  return request(`/tasks/${taskNumber}/health`)
}

export interface PhoenixResult {
  ok: boolean
  old_task: number
  new_task?: number
  already?: boolean
  generation?: number
  summary?: string
  health?: { score: number; reasons: string[] }
}
/** Retire this thread and restart it from its ashes (owner/super admin). */
export function phoenixTask(taskNumber: number | string, dryRun = false): Promise<PhoenixResult> {
  return request(`/tasks/${taskNumber}/phoenix${dryRun ? '?dry_run=1' : ''}`, { method: 'POST' })
}

/** One REAL step of the Phoenix (neo/web/phoenix.py STAGES). */
export interface PhoenixStage { key: string; label: string }
/** An async Phoenix: the server reports the step it is actually in. */
export interface PhoenixJob {
  job: string
  task_number: number
  state: 'running' | 'done' | 'error'
  stage: string
  stage_index: number
  /** Stage keys finished so far (all of them once state is 'done'). */
  done: string[]
  stages: PhoenixStage[]
  elapsed_ms: number
  result?: PhoenixResult
  error?: { error: string; detail?: string }
}
/** Start a Phoenix without waiting on it: 202 + a job to poll. */
export function startPhoenixJob(taskNumber: number | string): Promise<PhoenixJob | PhoenixResult> {
  return request(`/tasks/${taskNumber}/phoenix?async=1`, { method: 'POST' })
}
/** Where a started Phoenix is right now. */
export function getPhoenixJob(taskNumber: number | string, jobId: string): Promise<PhoenixJob> {
  return request(`/tasks/${taskNumber}/phoenix/jobs/${encodeURIComponent(jobId)}`)
}

// ---- Free personal accounts ----------------------------------
export type OnboardingInvite = { id: string; role: string; invited_by: string; created_at: number }
export type OnboardingState = {
  personal: boolean
  state: 'member' | 'ready_seat' | 'ready_key' | 'needs_credential'
  seat_connected: boolean
  byok_providers: string[]
  invites: OnboardingInvite[]
  key_providers: string[]
}
export function getOnboarding(signal?: AbortSignal): Promise<OnboardingState> {
  return request('/me/onboarding', { signal })
}
export function setAiKey(provider: string, apiKey: string): Promise<OnboardingState> {
  return request('/me/ai-key', { method: 'POST', body: JSON.stringify({ provider, api_key: apiKey }) })
}
export function clearAiKey(provider: string): Promise<OnboardingState> {
  return request(`/me/ai-key/${encodeURIComponent(provider)}`, { method: 'DELETE' })
}
export function acceptInvite(id: string): Promise<{ ok: boolean; role: string }> {
  return request(`/me/invites/${encodeURIComponent(id)}/accept`, { method: 'POST' })
}

// ---------------------------------------------------------------------------
// Text Neo: Settings -> Phone -> Text messaging. ONE button
// files the exact Twilio fee quote as a decision card for the super admin;
// nothing is created or charged at Twilio until that card is approved.
// Server: neo/web/routes/sms.py, neo/domain/sms_setup.py.
// ---------------------------------------------------------------------------
export type SmsState =
  | 'not_connected' | 'connected' | 'needs_registration' | 'awaiting_approval'
  | 'submitting' | 'submitted' | 'live' | 'rejected'

export interface SmsFee { id: string; label: string; usd: number; kind: string }

export interface SmsQuote {
  currency: 'USD'
  one_time: SmsFee[]
  monthly: SmsFee[]
  usage: SmsFee[]
  one_time_total: number
  monthly_total: number
  not_charged: string
  source: string
  read_on: string
  sources: string[]
  hash?: string
}

export interface SmsStatus {
  ok?: boolean
  state: SmsState
  number: string
  webhook_url: string
  quote: SmsQuote | null
  request_id: string
  brand_status: string
  campaign_status: string
  reason: string
  error: string
  replies_enabled: boolean
  can_manage?: boolean
  connection_error?: string
  missing?: { key: string; label: string }[]
  facts?: Record<string, string>
  ein_on_file?: boolean
}

export function getSmsStatus(signal?: AbortSignal): Promise<SmsStatus> {
  return request('/sms/status', { signal })
}

export function turnOnSms(fields?: Record<string, string>): Promise<SmsStatus> {
  return request('/sms/turn-on', { method: 'POST', body: JSON.stringify(fields ? { fields } : {}) })
}
