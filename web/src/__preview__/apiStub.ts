// Preview-only stand-in for ../lib/api (aliased in vite.preview.config.ts).
export type OrgHomeTemplate = any
export type SelfmodBranch = any
export type SelfmodPromotion = any
export async function listSelfmodPending() {
  return { deploy_branch: 'main', branches: [], staging: null }
}
const t = Math.floor(Date.now() / 1000)
export async function listSelfmodHistory() {
  return { now: t, promotions: [
    { id: 9, branch: 'selfmod/sample-a', sha: 'aaaaaaaaaa', approver: 'avery@example.com', status: 'refused',
      detail: '2 test(s) fail on this branch that pass on main (baseline 17 failing, candidate 12)', prev_deploy_sha: null,
      created_at: t - 600, decided_at: t - 600, title: 'Sample change A' },
    { id: 8, branch: 'selfmod/sample-b', sha: 'bbbbbbbbbb', approver: 'avery@example.com', status: 'refused',
      detail: '2 test(s) fail on this branch that pass on main (baseline 17 failing, candidate 12)', prev_deploy_sha: null,
      created_at: t - 1400, decided_at: t - 1400, title: "Sample change B, with a title long enough to wrap onto a second line of the card" },
    { id: 7, branch: 'selfmod/sample-a', sha: 'aaaaaaaaaa', approver: 'avery@example.com', status: 'refused',
      detail: '2 test(s) fail on this branch that pass on main', prev_deploy_sha: null,
      created_at: t - 3000, decided_at: t - 3000, title: 'Sample change A' },
    { id: 6, branch: 'selfmod/sample-c', sha: 'cccccccccc', approver: 'avery@example.com', status: 'promoted',
      detail: null, prev_deploy_sha: 'ddddddd', created_at: t - 9000, decided_at: t - 9000,
      title: "Sample change C, with a longer title that shows how the row truncates" },
  ] }
}
export async function promoteSelfmod() { return { ok: true } }
export async function promoteSelfmodBatch() { return { accepted: [], skipped: [] } }
export async function resolveSelfmod(_b: string, _r: string) { return { ok: true, task_number: 12 } }
export async function retireSelfmod() { return { ok: true } }

// --- reactions preview -----------------------------------
export type ReactionSummary = { emoji: string; count: number; mine: boolean; reactors: string[] }
export async function fetchRecentEmojis() {
  return { emojis: ['👍', '✅', '🎉', '😂', '🙏', '🔥', '👀', '❤️'] }
}
export function stableAttachmentSrc(u: string) { return u }
export async function toggleReaction() { return { ok: true } }
export async function fetchReactionsBatch() { return { reactions: {} } }

// Preview data is FICTIONAL (example.com people, made-up device): screenshots
// from this harness get posted, so no real names or addresses here.
// --- sharing-row preview (UI condense mock) ------------------
export type Participant = { email: string; via?: string }
export async function getParticipants(_taskNumber: number | string, _signal?: AbortSignal) {
  return {
    owner: 'avery@example.com',
    participants: [
      { email: 'jordan.vale@example.com' },
      { email: 'sam@example.com' },
      { email: 'riley@example.com' },
      { email: 'morgan.ash@example.com' },
      { email: 'casey@example.com' },
      { email: 'drew@example.com' },
    ],
  }
}
export async function addParticipant() { return { ok: true } }
export async function removeParticipant() { return { ok: true } }
export async function inviteToOrg() { return { ok: true } }
export async function getMe() { return { email: 'avery@example.com', name: 'Avery Quinn', accounts: [] } }
export async function searchContacts() { return { contacts: [] } }

// --- chat-bars preview (UI condense mock) --------------------
export async function getModels() { return { models: [{ id: '', label: 'Default' }] } }
export async function getSettings() { return { timezone: 'America/Los_Angeles' } }
export async function getTaskChannels() { return { channels: [{ kind: 'web', label: 'Neo web' }] } }
export async function connectChannel() { return { ok: true } }
export async function disconnectChannel() { return { ok: true } }
export type Pin = { task_number: number; card_id: string; title?: string }
export async function getPins(_signal?: AbortSignal) { return { ok: true, pins: [] } }
export async function addPin() { return { ok: true } }
export async function removePin() { return { ok: true } }
export async function fetchContactSources() { return { sources: [] } }
export async function lookupContact() { return { contact: null } }
export async function transcribeAudio() { return { text: '' } }

// --- real-page preview (mocks must be the REAL
// TaskChatPage, not a hand-built comparison scene) ------------------------
export class ApiError extends Error {
  status: number
  payload: unknown
  code?: string
  constructor(status: number, message: string, payload?: unknown, code?: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.payload = payload
    this.code = code
  }
}
const now = Math.floor(Date.now() / 1000)
const STUB_MESSAGES = [
  ...Array.from({ length: 16 }).map((_, i) => ({
    id: i + 1,
    kind: 'message' as const,
    body: `Renewal line item #${i + 1}: checking the seat count against last quarter's invoice.`,
    created_at: now - (16 - i) * 90,
  })),
  { id: 17, kind: 'message' as const, is_owner: true,
    body: "Can you pull the renewal numbers together before Friday?", created_at: now - 120 },
  { id: 18, kind: 'message' as const,
    body: "On it, I'll have a draft by tomorrow morning.", created_at: now - 60 },
]
// `?links` = a reply with an outside link and an in-app link (
// the long-press link menu before and after the pane is used).
// neo/web/tests/test_pane_link_longpress_e2e.py.
const LINK_MESSAGES = [
  { id: 19, kind: 'message' as const,
    body: 'The renewal sheet is [on the vendor site](https://example.com/renewal) and the prior thread is [task 12](/app/tasks/12).',
    created_at: now - 30 },
]
// `?long` = a thread far taller than any screen, with bubbles whose height
// depends on the width (long prose + a code block), so rotating rewraps it.
// Used by e2e/rotateScroll.spec.ts.
const LONG_MESSAGES = Array.from({ length: 60 }).map((_, i) => ({
  id: i + 1,
  kind: 'message' as const,
  is_owner: i % 5 === 4,
  body: i % 7 === 3
    ? 'Here is the change:\n\n```ts\nconst pinned = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 160 // line ' + (i + 1) + '\n```'
    : `Message ${i + 1}. ` + 'Checking the seat count against last quarter\'s invoice and the renewal terms. '.repeat(1 + (i % 4)),
  created_at: now - (60 - i) * 90,
}))
// `?attachment` = an attached photo in the thread, inline in Neo's reply and
// as a user's attachment tile (Download in the viewer, the link
// menu and on hover). e2e/attachmentDownload.spec.ts.
const ATT = '/api/tasks/4201/attachments/IMG_6922.jpeg?sig=stub.sig'
const ATTACHMENT_MESSAGES = [
  { id: 19, kind: 'message' as const, is_owner: true, body: 'Here is the photo.',
    attachments: [{ name: 'IMG_6922.jpeg', url: ATT }], created_at: now - 40 },
  { id: 20, kind: 'message' as const,
    body: `Got it: [IMG_6922.jpeg](${ATT})\n\n![IMG_6922.jpeg](${ATT})`, created_at: now - 30 },
]
// `?gallery` = a long thread full of inline images: files that
// exist, one never saved (hv_phone.png, 404), one linked into another task
// (4248, 404) and one whose first request fails (flaky.png). Used by
// e2e/imageUnavailable.spec.ts, which plays the server.
const GALLERY_MESSAGES = Array.from({ length: 48 }).map((_, i) => {
  const img = (f: string, t = 4201) => `![${f}](/api/tasks/${t}/attachments/${f})`
  const special: Record<number, string> = {
    2: `Lead article at phone width.\n\n${img('lead_phone_top.png', 4248)}`,
    3: `Re-linked to this task.\n\n${img('lead_phone_top.png')}`,
    6: `Hero edits.\n\n${img('hv_phone.png')}\n${img('hv_desk.png')}`,
    10: `A shot whose first request fails.\n\n${img('flaky.png')}`,
  }
  return {
    id: i + 1,
    kind: 'message' as const,
    is_owner: i % 6 === 5,
    body: special[i] ?? `Step ${i + 1}. Checking the render.\n\n${img(`shot_${i + 1}.png`)}`,
    created_at: now - (48 - i) * 120,
  }
})
// `?pilot` = a background Pane Pilot stop that needs the human:
// the thread message carries its own "Open browser" action.
const PILOT_STOP = {
  id: 9001,
  kind: 'message' as const,
  is_reminder: true,
  body: '🧭 **Pane Pilot stopped** (background run 00000001): "Sign in to Google Cloud console". ' +
    'Needs the human: Google is asking for the account password ' +
    'Page: https://accounts.google.com/v3/signin/challenge/pwd ' +
    'Look at the pane now (pane_status + read) and carry the task on; ask the user only for what the page itself needs from them.',
  created_at: now - 30,
}
// `?badge=needs_you|neo|idle` = what GET /api/browser-pane/<n>/badge answers
// for the header Browser button; absent = no session.
export async function getPaneBadge(_task: number, _signal?: AbortSignal) {
  const b = typeof window !== 'undefined' ? new URLSearchParams(window.location.search).get('badge') : null
  if (!b) return { ok: true, session: false }
  return { ok: true, session: true, state: b, platform: 'web', runtime: 'desktop',
           device: 'Demo-Laptop.local',
           url: 'https://accounts.google.com/v3/signin/challenge/pwd' }
}
const STUB_TOOLS = [
  { key: 'outlook', label: 'Outlook', icon_url: null },
  { key: 'github', label: 'GitHub', icon_url: null },
  { key: 'slack', label: 'Slack', icon_url: null },
  { key: 'calendar', label: 'Google Calendar', icon_url: null },
  { key: 'clickup', label: 'ClickUp', icon_url: null },
  { key: 'notion', label: 'Notion', icon_url: null },
  { key: 'readai', label: 'Read.AI', icon_url: null },
  { key: 'drive', label: 'Drive', icon_url: null },
  { key: 'teams', label: 'Teams', icon_url: null },
  { key: 'hubspot', label: 'HubSpot', icon_url: null },
]
export async function getTask(taskNumber: number | string, _signal?: AbortSignal, _tail?: number) {
  const params = typeof window !== 'undefined' ? new URLSearchParams(window.location.search) : null
  const empty = !!params?.has('empty')
  const long = !!params?.has('long')
  return {
    task: {
      task_number: Number(taskNumber),
      title: empty ? 'New conversation' : 'Q4 renewal follow-up',
      // ?done: a finished task (the state the Phoenix button shows in).
      status: (params?.has('done') ? 'done' : 'pending') as 'pending' | 'done',
      cost_usd: empty ? 0 : 0.42,
      cost_turns: empty ? 0 : 3,
      starred: false,
      // ?tools=N: N tool chips (the phone header's "+N" chip).
      tools: empty ? [] : params?.get('tools')
        ? STUB_TOOLS.slice(0, Number(params.get('tools')) || 0)
        : STUB_TOOLS.slice(0, 4),
    },
    messages: empty ? [] : long ? LONG_MESSAGES : params?.has('gallery') ? GALLERY_MESSAGES : params?.has('pilot') ? [...STUB_MESSAGES, PILOT_STOP]
      : params?.has('links') ? [...STUB_MESSAGES, ...LINK_MESSAGES]
      : params?.has('attachment') ? [...STUB_MESSAGES, ...ATTACHMENT_MESSAGES] : STUB_MESSAGES,
    last_id: empty ? null : long ? LONG_MESSAGES.length : params?.has('gallery') ? GALLERY_MESSAGES.length : params?.has('attachment') ? 20 : params?.has('links') ? 19 : 18,
    is_live: false,
  }
}
export async function getMessagesSince() { return { messages: [], last_id: null } }
export async function getMessagesBefore() { return { messages: [], has_more_before: false } }
// preview-photos.html sets __PHOTO_UPLOAD_URL to a local server that runs the
// REAL attachment save, so the multi-photo path can be driven end to end with
// the same multipart shape lib/api.ts postMessage sends.
export async function postMessage(
  _taskNumber?: number | string,
  body?: string,
  opts?: { files?: File[] },
) {
  const url = (window as unknown as { __PHOTO_UPLOAD_URL?: string }).__PHOTO_UPLOAD_URL
  if (url) {
    const fd = new FormData()
    fd.append('body', body ?? '')
    for (const f of opts?.files ?? []) fd.append('files', f, f.name)
    const r = await fetch(url, { method: 'POST', body: fd })
    return r.json()
  }
  return { id: 'stub', created_at: now }
}
export async function sendDraft() { return { ok: true } }
export async function discardDraft() { return { ok: true } }
export async function confirmAction() { return { ok: true } }
export async function dismissAction() { return { ok: true } }
export async function deleteTask() { return { ok: true } }
export async function updateTaskSummary() { return { ok: true } }
export async function renameTaskTitle() { return { ok: true } }
export async function setTaskModel() { return { ok: true } }
export async function setTaskRuntime() { return { ok: true } }
export async function setTaskStarred() { return { ok: true } }
export async function setSelfDriving() { return { ok: true } }
export async function generateAutopilotPrompt() { return { prompt: '' } }

// --- auto-stub: every remaining lib/api export, generic no-op/empty-shape ---
export type AccessRequestResult = any
export type AddParticipantResult = any
export type AppCard = any
export type AppLaunch = any
export type AppStatus = any
export type AppSummary = any
export type AppUiFile = any
export type AppUiManifest = any
export type AttachmentShares = any
export type AutopilotPersona = any
export type AutopilotSettings = any
export type AvailabilityWindow = any
export type BorrowRequest = any
export type BorrowRequestsPayload = any
export type CallStats = any
export type CanonicalDraft = any
export type CatalogApp = any
export type CatalogAvailable = any
export type ChangeRequest = any
export type ChangeRequestStage = any
export type ConnectDescribe = any
export type ConnectMeta = any
export type ConnectMethod = any
export type ConnectSession = any
export type ConnectState = any
export type Contact = any
export type ContactLookup = any
export type ContactLookupStatus = any
export type ContactSource = any
export type DesktopDevice = any
export type DraftAttachment = any
export type DraftMeta = any
export type DraftPatch = any
export type DraftSendSnapshot = any
export type DraftStatus = any
export type FileRow = any
export type FilesPayload = any
export type HomeCard = any
export type HomeRow = any
export type HomeSnapshot = any
export type HomeSnapshotSource = any
export type HomeSummary = any
export type HomeTile = any
export type InboxMessage = any
export type InboxMessageFull = any
export type IntegrationActionResult = any
export type IntegrationGroup = any
export type IntegrationLiveStatus = any
export type IntegrationRow = any
export type IntegrationStatus = any
export type IntegrationSummary = any
export type IntegrationsPayload = any
export type Ladder = any
export type LifecycleAction = any
export type Me = any
export type Meeting = any
export type MeetingAttendee = any
export type MessageKind = any
export type MessagesPage = any
export type MethodStatus = any
export type MethodType = any
export type ModelOption = any
export type ModelRouteRow = any
export type ModelSpend = any
export type ModelSpendRow = any
export type Msg = any
export const NEO_INVITE_TTL_HOURS: any = undefined
export type NeoCheckResult = any
export type NeoFleet = any
export type NeoInvite = any
export type NeoInviteTtlHours = any
export type NeoReleaseChannel = any
export type NeoReleaseJob = any
export type NeoReleases = any
export type NeoSharingInstance = any
export type NeoSigningKey = any
export type NeoSigningKeyAction = any
export type NeoSigningKeyState = any
export type NeoUpdateHistoryRow = any
export type NeoUpdateSettings = any
export type NeoUpdateStatus = any
export type NeoUpdates = any
export type NotificationKind = any
export type NotificationRow = any
export type OrgApp = any
export type OrgAppPermission = any
export type OrgDomain = any
export type OrgGroup = any
export type OrgInfo = any
export type OrgMember = any
export type OrgSettings = any
export type PhoneConfig = any
export type PostMessageResult = any
export type PushPubKey = any
export type Reminder = any
export type ReminderPatch = any
export type RouteCandidate = any
export type ScheduledJob = any
export type SeatMeterRow = any
export type SeatStatus = any
export type SeatUsage = any
export type SecretField = any
export type SecretMeta = any
export type SelfmodBatchResponse = any
export type SelfmodBranchDetail = any
export type SelfmodCardStatus = any
export type SelfmodCommit = any
export type SelfmodGithubStatus = any
export type SelfmodLedgerEvent = any
export type SelfmodResolveAsk = any
export type SelfmodStagingRun = any
export type SelfmodSuitesSettings = any
export type SetupRecipe = any
export type SetupRow = any
export type SetupSaveResult = any
export type SetupStatus = any
export type SharingPolicy = any
export type Skill = any
export type SlackChannelOption = any
export type SourceEnvelope = any
export type SourceErrors = any
export type SourceHealth = any
export type StartedCall = any
export type Surface = any
export type SurfaceKey = any
export type TaskCard = any
export type TaskChannel = any
export type TaskDetail = any
export type TaskKind = any
export type TaskStatus = any
export type TaskSummary = any
export type TeamsCandidate = any
export type TeamsChannel = any
export type TeamsChannelOption = any
export type TeamsMember = any
export type ThreadAttachment = any
export type ThreadCardPayload = any
export type ThreadLifecycle = any
export type ThreadMessage = any
export type ToolChip = any
export type TriageCounts = any
export type TriageItem = any
export type TriagePayload = any
export type TriagePriority = any
export type UserSettings = any
export type VaultEntry = any
export type VaultEntryPatch = any
export type VaultKind = any
export type VaultSecrets = any
export async function addDraftAttachment(..._args: any[]): Promise<any> { return {} }
export async function addOrgAppOwner(..._args: any[]): Promise<any> { return {} }
export async function addOrgDomain(..._args: any[]): Promise<any> { return {} }
export async function addOrgGroupMember(..._args: any[]): Promise<any> { return {} }
export async function addTeamsMember(..._args: any[]): Promise<any> { return {} }
export async function advanceConnect(..._args: any[]): Promise<any> { return {} }
export async function appShareLink(..._args: any[]): Promise<any> { return {} }
export async function appSummary(..._args: any[]): Promise<any> { return {} }
export async function approveBorrow(..._args: any[]): Promise<any> { return {} }
export async function archiveInboxMessage(..._args: any[]): Promise<any> { return {} }
export async function archiveTask(..._args: any[]): Promise<any> { return {} }
export async function bookScheduleSlot(..._args: any[]): Promise<any> { return {} }
export async function buildChangeRequest(..._args: any[]): Promise<any> { return {} }
export async function bulkLifecycle(..._args: any[]): Promise<any> { return {} }
export async function cancelConnect(..._args: any[]): Promise<any> { return {} }
export async function cancelReminder(..._args: any[]): Promise<any> { return {} }
export async function cancelScheduledDraft(..._args: any[]): Promise<any> { return {} }
export async function chatAboutOrgApp(..._args: any[]): Promise<any> { return {} }
export async function checkNeoUpdates(..._args: any[]): Promise<any> { return {} }
export async function claimPhoneNumber(..._args: any[]): Promise<any> { return {} }
export async function connectSeat(..._args: any[]): Promise<any> { return {} }
export async function copyOrgApp(..._args: any[]): Promise<any> { return {} }
export async function createNeoInvite(..._args: any[]): Promise<any> { return {} }
export async function createOrgGroup(..._args: any[]): Promise<any> { return {} }
export async function createTask(..._args: any[]): Promise<any> { return {} }
export async function createVaultEntry(..._args: any[]): Promise<any> { return {} }
export async function cutNeoBeta(..._args: any[]): Promise<any> { return {} }
export async function declineChangeRequest(..._args: any[]): Promise<any> { return {} }
export async function deleteDraftAttachment(..._args: any[]): Promise<any> { return {} }
export async function deleteOrgApp(..._args: any[]): Promise<any> { return {} }
export async function deleteOrgGroup(..._args: any[]): Promise<any> { return {} }
export async function deleteVaultEntry(..._args: any[]): Promise<any> { return {} }
export async function denyBorrow(..._args: any[]): Promise<any> { return {} }
export async function describeConnect(..._args: any[]): Promise<any> { return {} }
export async function disconnectIntegration(..._args: any[]): Promise<any> { return {} }
export async function disconnectSeat(..._args: any[]): Promise<any> { return {} }
export async function dismissAllTriage(..._args: any[]): Promise<any> { return {} }
export async function dismissTriageItem(..._args: any[]): Promise<any> { return {} }
export async function downloadNeoKeyBackup(..._args: any[]): Promise<any> { return {} }
export async function draftAttachmentPreviewUrl(..._args: any[]): Promise<any> { return {} }
export async function draftAttachmentUrl(..._args: any[]): Promise<any> { return {} }
export async function editChangeRequest(..._args: any[]): Promise<any> { return {} }
export async function enableIntegration(..._args: any[]): Promise<any> { return {} }
export async function endCall(..._args: any[]): Promise<any> { return {} }
export async function fallbackConnect(..._args: any[]): Promise<any> { return {} }
export async function getAppCard(..._args: any[]): Promise<any> { return {} }
export async function getAppUi(..._args: any[]): Promise<any> { return {} }
export async function getAttachmentShares(..._args: any[]): Promise<any> { return {} }
export async function getAvailability(..._args: any[]): Promise<any> { return {} }
export async function getBorrowRequests(..._args: any[]): Promise<any> { return {} }
export async function getDesktopStatus(..._args: any[]): Promise<any> { return {} }
export async function getDraftAttachments(..._args: any[]): Promise<any> { return {} }
export async function getDraftStatus(..._args: any[]): Promise<any> { return {} }
export async function getDraftThread(..._args: any[]): Promise<any> { return {} }
export async function getFiles(..._args: any[]): Promise<any> { return {} }
export async function getHome(..._args: any[]): Promise<any> { return {} }
export async function getHomeSnapshot(..._args: any[]): Promise<any> { return {} }
export async function getHomeTiles(..._args: any[]): Promise<any> { return {} }
export async function getOrgHomeTemplate(..._args: any[]): Promise<any> { return { cards: [{ id: 'hello' }], set: false } }
export async function putOrgHomeTemplate(..._args: any[]): Promise<any> { return {} }
export async function getInbox(..._args: any[]): Promise<any> { return {} }
export async function getInboxMessage(..._args: any[]): Promise<any> { return {} }
export async function getIntegrationStatus(..._args: any[]): Promise<any> { return {} }
export async function getIntegrations(..._args: any[]): Promise<any> { return {} }
export async function getMeetings(..._args: any[]): Promise<any> { return {} }
export async function getModelRoutes(..._args: any[]): Promise<any> { return {} }
export async function getModelSpend(..._args: any[]): Promise<any> { return {} }
export async function getNeoReleases(..._args: any[]): Promise<any> { return {} }
export async function getNeoSigningKey(..._args: any[]): Promise<any> { return {} }
export async function getNeoUpdates(..._args: any[]): Promise<any> { return {} }
export async function getNotificationChannels(..._args: any[]): Promise<any> { return {} }
export async function getNotifications(..._args: any[]): Promise<any> { return {} }
export async function getOrgAppPermissions(..._args: any[]): Promise<any> { return {} }
export async function getOrgDomains(..._args: any[]): Promise<any> { return {} }
export async function getOrgGroup(..._args: any[]): Promise<any> { return {} }
export async function getOrgMembers(..._args: any[]): Promise<any> { return {} }
export async function getStorage() { return { state: 'unset', reason: '', rows: [], explain: [], kept: '', disk: { total: 0, used: 0, free: 0 }, temp: { bytes: null, at: null, budget: null, start: null, target: null, by_kind: {} }, threads: [], running: false, preview: null, last: null } }
export async function setStorage() { return getStorage() }
export async function runStorage() { return { started: true } }
export async function getOrgSettings(..._args: any[]): Promise<any> { return {} }
export async function getPhone(..._args: any[]): Promise<any> { return {} }
export async function getPushPubKey(..._args: any[]): Promise<any> { return {} }
export async function getReminders(..._args: any[]): Promise<any> { return {} }
export async function getScheduledJobs(..._args: any[]): Promise<any> { return {} }
export async function getSeatUsage(..._args: any[]): Promise<any> { return {} }
export async function getSelfmodBranch(..._args: any[]): Promise<any> { return {} }
export async function getSelfmodSettings(..._args: any[]): Promise<any> { return {} }
export async function getSetupManifest(..._args: any[]): Promise<any> { return {} }
export async function getSetupStatus(..._args: any[]): Promise<any> { return {} }
export async function getSkills(..._args: any[]): Promise<any> { return {} }
export async function getTaskCard(..._args: any[]): Promise<any> { return {} }
export async function getTasks(..._args: any[]): Promise<any> { return {} }
export async function getTeamsChannels(..._args: any[]): Promise<any> { return {} }
export async function getTeamsMembers(..._args: any[]): Promise<any> { return {} }
export async function getThreadCard(..._args: any[]): Promise<any> { return {} }
export async function getTriage(..._args: any[]): Promise<any> { return {} }
export async function installNeoUpdate(..._args: any[]): Promise<any> { return {} }
export async function inviteMember(..._args: any[]): Promise<any> { return {} }
export async function isAdminRole(..._args: any[]): Promise<any> { return {} }
export async function keepTriageItem(..._args: any[]): Promise<any> { return {} }
export async function listChangeRequests(..._args: any[]): Promise<any> { return {} }
export async function listNeoInstallations(..._args: any[]): Promise<any> { return {} }
export async function listNeoInvites(..._args: any[]): Promise<any> { return {} }
export async function listOrgApps(..._args: any[]): Promise<any> { return {} }
export async function listOrgGroups(..._args: any[]): Promise<any> { return {} }
export async function listSlackChannels(..._args: any[]): Promise<any> { return {} }
export async function listTeamsChannels(..._args: any[]): Promise<any> { return {} }
export async function listVault(..._args: any[]): Promise<any> { return {} }
export async function logoutOne(..._args: any[]): Promise<any> { return {} }
export async function markNotificationsRead(..._args: any[]): Promise<any> { return {} }
export async function mintAppUrl(..._args: any[]): Promise<any> { return {} }
export async function neoPublicKeyUrl(..._args: any[]): Promise<any> { return {} }
export async function neoSigningKeyAction(..._args: any[]): Promise<any> { return {} }
export async function openTriageItem(..._args: any[]): Promise<any> { return {} }
export async function patchPhone(..._args: any[]): Promise<any> { return {} }
export async function pauseIntegration(..._args: any[]): Promise<any> { return {} }
export async function pollConnect(..._args: any[]): Promise<any> { return {} }
export async function publishNeoStable(..._args: any[]): Promise<any> { return {} }
export async function purgeTask(..._args: any[]): Promise<any> { return {} }
export function lifecycleNote(): string { return "" }
export async function putNeoUpdateSettings(..._args: any[]): Promise<any> { return {} }
export async function recordCallTurn(..._args: any[]): Promise<any> { return {} }
export async function refreshIntegration(..._args: any[]): Promise<any> { return {} }
export async function removeMember(..._args: any[]): Promise<any> { return {} }
export async function removeOrgAppOwner(..._args: any[]): Promise<any> { return {} }
export async function removeOrgDomain(..._args: any[]): Promise<any> { return {} }
export async function removeOrgGroupMember(..._args: any[]): Promise<any> { return {} }
export async function renameOrgGroup(..._args: any[]): Promise<any> { return {} }
export async function replyFromCard(..._args: any[]): Promise<any> { return {} }
export async function reportCallReply(..._args: any[]): Promise<any> { return {} }
export async function requestBorrow(..._args: any[]): Promise<any> { return {} }
export async function requestConnectAccess(..._args: any[]): Promise<any> { return {} }
export async function resolveTeamsPerson(..._args: any[]): Promise<any> { return {} }
export async function respondToMeeting(..._args: any[]): Promise<any> { return {} }
export async function restoreTask(..._args: any[]): Promise<any> { return {} }
export async function revealVaultEntry(..._args: any[]): Promise<any> { return {} }
export async function revokeNeoInstallation(..._args: any[]): Promise<any> { return {} }
export async function revokeNeoInvite(..._args: any[]): Promise<any> { return {} }
export async function rotateApiKey(..._args: any[]): Promise<any> { return {} }
export async function runApp(..._args: any[]): Promise<any> { return {} }
export async function saveSetupCredentials(..._args: any[]): Promise<any> { return {} }
export async function scheduleDraft(..._args: any[]): Promise<any> { return {} }
export async function searchPhoneNumbers(..._args: any[]): Promise<any> { return {} }
export async function searchTasks(..._args: any[]): Promise<any> { return {} }
export async function setAppVisibility(..._args: any[]): Promise<any> { return {} }
export async function setConnectionRuntime(..._args: any[]): Promise<any> { return {} }
export async function setConnectionSharing(..._args: any[]): Promise<any> { return {} }
export async function setMemberRole(..._args: any[]): Promise<any> { return {} }
export async function setModelRoute(..._args: any[]): Promise<any> { return {} }
export async function setOrgAllowAll(..._args: any[]): Promise<any> { return {} }
export async function setOrgAppArchived(..._args: any[]): Promise<any> { return {} }
export async function setOrgAppPermission(..._args: any[]): Promise<any> { return {} }
export async function setOrgAppScratchMaxMb(..._args: any[]): Promise<any> { return {} }
export async function setOrgModels(..._args: any[]): Promise<any> { return {} }
export async function setScheduledJobEnabled(..._args: any[]): Promise<any> { return {} }
export async function setSelfmodSuitesOn(..._args: any[]): Promise<any> { return {} }
export async function setTeamsChannel(..._args: any[]): Promise<any> { return {} }
export async function shareAttachmentPublic(..._args: any[]): Promise<any> { return {} }
export async function shareOrgApp(..._args: any[]): Promise<any> { return {} }
export async function shareOrgAppGroup(..._args: any[]): Promise<any> { return {} }
export async function stageSelfmod(..._args: any[]): Promise<any> { return {} }
export async function startCall(..._args: any[]): Promise<any> { return {} }
export async function startConnect(..._args: any[]): Promise<any> { return {} }
export async function stopSelfmod(..._args: any[]): Promise<any> { return {} }
export async function stopTask(..._args: any[]): Promise<any> { return {} }
// Model + heartbeat samples (model): ids are real Claude model ids,
// nothing else here names a real org, person or device.
const _model = (ids: string[], requested = false) => ({
  ids, requested, source: requested ? 'requested' : 'transcript',
  labels: ids.map(i => ({ 'claude-opus-5-5': 'Opus 5.5', 'claude-sonnet-5-5': 'Sonnet 5.5', 'claude-haiku-5-5': 'Haiku 5.5' } as Record<string, string>)[i] ?? i),
  label: ({ 'claude-opus-5-5': 'Opus 5.5', 'claude-sonnet-5-5': 'Sonnet 5.5', 'claude-haiku-5-5': 'Haiku 5.5' } as Record<string, string>)[ids[0]] ?? ids[0],
})
const _hb = (now: number, span: number, shape: (i: number) => number | null) => ({
  start: now - span, step: Math.max(60, Math.floor(span / 30)), counts: Array.from({ length: 30 }, (_, i) => shape(i)),
})
const _quietAfter = (n: number) => (i: number) => (i < n ? 2 + ((i * 7) % 9) : 0)
export async function getTaskWorkers(..._args: any[]): Promise<any> {
  // Worker panel preview: one of each live shape plus finished.
  const now = Math.floor(Date.now() / 1000)
  if (typeof location !== 'undefined' && /[?&]workers=none/.test(location.search)) {
    return { task_number: 4201, scan_failed: false, workers: [], inflight: false, items: [], now }
  }
  // ?workers=failed: a failure that nothing followed yet (badge alerts and names it).
  const freshFail = typeof location !== 'undefined' && /[?&]workers=failed/.test(location.search)
  const fewHb = typeof location !== 'undefined' && /[?&]hb=few/.test(location.search)
  return {
    task_number: 4201, scan_failed: false, inflight: true, now,
    workers: [{ pid: 41234, age_secs: 95 }],
    items: [
      { id: 'turn:41234', kind: 'turn', name: 'Current turn', status: 'running', started_at: now - 95,
        last_activity_at: now - 4, last_line: 'Using Bash', cost_usd: null, device: null, tab: null, stoppable: true,
        model: { ..._model(['claude-opus-5-5']), source: 'turn' }, heartbeat: _hb(now, 1800, i => (i < 28 ? null : 6 + i % 3)) },
      { id: 'job:crawl-catalog', kind: 'job', name: 'crawl-catalog', status: 'running', started_at: now - 1800,
        last_activity_at: now - 40, last_line: 'Stage 2 of 4: fetching catalog pages (412/980)',
        cost_usd: null, device: null, tab: null, stoppable: true,
        model: _model(['claude-sonnet-5-5', 'claude-haiku-5-5']),
        // ?hb=few: one event only, so the detail header hides its heartbeat strip.
        heartbeat: fewHb ? _hb(now, 1800, i => (i < 29 ? null : 1)) : _hb(now, 1800, i => 3 + ((i * 5) % 11)) },
      { id: 'job:report-sample', kind: 'job', name: 'report-sample', status: 'possibly_hung', started_at: now - 2400,
        last_activity_at: now - 1260, last_line: 'Drafting section 3 of 5', cost_usd: null, device: null, tab: null, stoppable: true,
        model: _model(['claude-sonnet-5-5'], true), heartbeat: _hb(now, 1800, _quietAfter(9)) },
      { id: 'pane:p-7f3a', kind: 'pane', name: 'Pane Pilot: sign in to the sample portal', status: 'running',
        started_at: now - 600, last_activity_at: now - 120, last_line: 'Filling the sign-in form',
        cost_usd: null, device: 'Test Laptop', tab: 'portal.example.com', run: 'p-7f3a', stoppable: true },
      { id: 'job:build-dist', kind: 'job', name: 'build-dist', status: 'done', started_at: now - 7200,
        finished_at: now - 6900, last_activity_at: now - 6900, last_line: 'built in 41.2s', cost_usd: null,
        device: null, tab: null, stoppable: false, model: null, heartbeat: _hb(now - 6900, 300, i => 1 + (i % 4)) },
      // A finished background Claude job: the runner priced the sessions its
      // claude shim tagged and wrote cost.json. A wrapper
      // script's figure is a lower bound, shown with a >=.
      { id: 'job:summarize-sample', kind: 'job', name: 'summarize-sample', status: 'done', started_at: now - 3600,
        finished_at: now - 3300, last_activity_at: now - 3300, last_line: 'Wrote the summary for 14 tickets',
        model: _model(['claude-haiku-5-5']), heartbeat: _hb(now - 3300, 300, _quietAfter(26)),
        cost_usd: 1.2345, cost_lower_bound: true,
        cost_note: "Claude calls made through this job's claude, priced at API rates; a lower bound: Claude started any other way is not counted; run on a seat, so this is the API-rate equivalent, not money billed.",
        device: null, tab: null, stoppable: false },
      // A finished job whose log held only runner bookkeeping: the server now
      // sends a plain verdict, never the "=== <utc> exit=0" marker (tidy).
      { id: 'job:notify-sample', kind: 'job', name: 'notify-sample', status: 'done', started_at: now - 5400,
        finished_at: now - 5300, last_activity_at: now - 5300, last_line: 'Finished', cost_usd: null,
        device: null, tab: null, stoppable: false },
      // A promotion job: the tile shows the engine's own verdict, parsed from
      // its final JSON / REFUSED / promoted line (detail).
      { id: 'job:ship-sample', kind: 'job', name: 'ship-sample', status: 'done', started_at: now - 4800,
        finished_at: now - 4700, last_activity_at: now - 4700, last_line: 'Shipped a1b2c3d', cost_usd: null,
        device: null, tab: null, stoppable: false },
      { id: 'job:sweep-sample', kind: 'job', name: 'sweep-sample', status: 'failed', started_at: now - (freshFail ? 90 : 20000),
        finished_at: now - (freshFail ? 30 : 19000), last_activity_at: now - (freshFail ? 30 : 19000), last_line: 'exit 1: ClickUp 429 rate limited',
        cost_usd: null, device: null, tab: null, stoppable: false,
        model: _model(['claude-sonnet-5-5'], true), heartbeat: _hb(now - 19000, 1000, _quietAfter(12)) },
    ],
  }
}
// Worker detail preview: sample data only, no real names.
const _thumb = (label: string, fill: string) =>
  'data:image/svg+xml;utf8,' + encodeURIComponent(
    `<svg xmlns="http://www.w3.org/2000/svg" width="160" height="100"><rect width="160" height="100" fill="${fill}"/>` +
    `<text x="80" y="55" font-family="sans-serif" font-size="13" fill="#fff" text-anchor="middle">${label}</text></svg>`)
export async function getTaskWorkerDetail(_n: any, id: string): Promise<any> {
  const list = await getTaskWorkers()
  const item = list.items.find((i: any) => i.id === id)
  const now = list.now
  if (!item) throw new Error('not found')
  const base = {
    task_number: 4201, item, now, exit: null, command: null, script: null, brief: null, progress: null,
    liveness: null, log: [], log_empty_hint: false, result: null, files: [], ship: null, pane: null,
    duration_secs: item.finished_at ? item.finished_at - (item.started_at || 0) : now - (item.started_at || now),
  }
  if (id === 'job:crawl-catalog') {
    return { ...base,
      command: 'bash crawl.sh',
      script: { name: 'crawl.sh', truncated: false, lines: ['#!/bin/bash', 'set -euo pipefail', 'claude -p --model sample-model "$(cat CRAWL_BRIEF.md)"'] },
      brief: { name: 'CRAWL_BRIEF.md', truncated: true, lines: [
        '# Crawl the sample catalog', '', 'Fetch every catalog page on the sample site and record the title,',
        'price and availability of each item.', '', '- Write the rows to attachments/catalog-sample.csv',
        '- Save a screenshot of the first page as attachments/catalog-first-page.png',
        '- Write RESULT_CRAWL.md with what you found', '', 'Rules:', '- Stay on the sample site.', '- Retry a page at most twice.'] },
      progress: { headline: 'Fetching catalog pages', done: false, updated: now - 12, stages: [
        { label: 'Read the sitemap', state: 'done', note: '980 pages listed' },
        { label: 'Fetch catalog pages', state: 'running', note: null, done: 412, total: 980 },
        { label: 'Parse items', state: 'queued', note: null },
        { label: 'Write the report', state: 'queued', note: null }] },
      liveness: { state: 'running', alive: true, exit: null, done: false, running_secs: 1800, last_activity_secs: 40 },
      log: [], log_empty_hint: true, model: item.model, stream_kind: 'transcript',
      stream: [
        { t: now - 300, kind: 'text', text: 'The sitemap lists 980 catalog pages. I will fetch them in batches of 50.' },
        { t: now - 280, kind: 'tool', text: 'Bash: python3 fetch.py --batch 7' },
        { t: now - 200, kind: 'tool', text: 'Read: catalog/page-0351.html' },
        { t: now - 150, kind: 'text', text: 'Page 351 has no price field; recording it as unavailable.' },
        { t: now - 90, kind: 'tool', text: 'Write: attachments/catalog-sample.csv' },
        { t: now - 40, kind: 'tool', text: 'Bash: python3 fetch.py --batch 9' }],
      files: [{ name: 'catalog-first-page.png', url: _thumb('catalog page 1', '#3b6ea5'), image: true, mtime: now - 900 }],
    }
  }
  if (id === 'job:ship-sample') {
    return { ...base, exit: 0,
      command: 'python3 tools/neo_promote.py --branch selfmod/sample-feature-2026-12-15 --task 4201',
      liveness: { state: 'finished', alive: false, exit: 0, done: true, running_secs: null, last_activity_secs: 4700 },
      log: ['[promote] fetch origin', '[promote] fast-forward check ok', '[promote] suite: 412 passed, 6 known failing (same as base)',
        '[promote] promoted: branch=selfmod/sample-feature-2026-12-15 sha=a1b2c3d4e5f6 restarted=3', '{', '  "ok": true,', '  "sha": "a1b2c3d4e5f6"', '}'],
      ship: { kind: 'promote', branch: 'selfmod/sample-feature-2026-12-15', sha: 'a1b2c3d4e5f6', outcome: 'shipped',
        reason: null, card: { task: 4201, draft_id: 'selfmod--sample-feature-2026-12-15' }, summary: 'Shipped a1b2c3d' },
    }
  }
  if (id === 'job:summarize-sample') {
    return { ...base, exit: 0,
      command: 'claude -p "$(cat SUMMARY_BRIEF.md)"',
      brief: { name: 'SUMMARY_BRIEF.md', truncated: false, lines: ['# Summarize the sample tickets', '', 'Read the 14 sample tickets and write RESULT_SUMMARY.md.'] },
      liveness: { state: 'finished', alive: false, exit: 0, done: true, running_secs: null, last_activity_secs: 3300 },
      log: ['Read 14 tickets from the sample board.', 'Grouped them into 4 themes.', 'Wrote RESULT_SUMMARY.md.', 'Wrote the summary for 14 tickets'],
      model: item.model, stream_kind: 'transcript',
      stream: [
        { t: now - 3500, kind: 'tool', text: 'Read: tickets-sample.csv' },
        { t: now - 3400, kind: 'text', text: 'Fourteen tickets, four clear themes. Writing the summary.' },
        { t: now - 3310, kind: 'tool', text: 'Write: RESULT_SUMMARY.md' }],
      result: { name: 'RESULT_SUMMARY.md', markdown: '# Ticket summary\n\n**14 tickets**, four themes:\n\n1. Sign-in loops (5)\n2. Slow course pages (4)\n3. Video captions (3)\n4. Other (2)\n\nNothing urgent is open.' },
      files: [
        { name: 'themes-chart.png', url: _thumb('themes chart', '#2f855a'), image: true, mtime: now - 3310 },
        { name: 'tickets-sample.csv', url: '#', image: false, mtime: now - 3320 }],
    }
  }
  if (id === 'job:sweep-sample') {
    return { ...base, exit: 1,
      command: 'python3 sweep.py --board sample',
      liveness: { state: 'stopped', alive: false, exit: 1, done: true, running_secs: null, last_activity_secs: 19000 },
      log: ['Sweeping the sample board', 'page 1: 50 tickets', 'page 2: 50 tickets', 'page 3: retrying after 429',
        'page 3: retrying after 429', 'Traceback (most recent call last):', '  File "…/sweep.py", line 88, in fetch',
        'RuntimeError: ClickUp 429 rate limited', 'exit 1: ClickUp 429 rate limited'],
    }
  }
  if (id.startsWith('pane:')) {
    return { ...base, pane: { goal: 'sign in to the sample portal', device: item.device, site: item.tab, summary: item.last_line } }
  }
  if (id === 'job:report-sample') {
    return { ...base, model: item.model, stream_kind: 'none', stream: [],
      command: 'bash report.sh', script: { name: 'report.sh', truncated: false, lines: ['claude -p --model claude-sonnet-5-5 "$(cat BRIEF.md)"'] },
      liveness: { state: 'possibly_hung', alive: true, exit: null, done: false, running_secs: 2400, last_activity_secs: 1260 },
      log: ['Drafting section 3 of 5'] }
  }
  if (id.startsWith('turn:')) {
    return { ...base, model: item.model, stream_kind: 'transcript', stream: [
      { t: now - 60, kind: 'text', text: 'Checking the worker panel tests before shipping.' },
      { t: now - 30, kind: 'tool', text: 'Bash: npx vitest run src/components/workers' }] }
  }
  return { ...base, exit: item.status === 'done' ? 0 : null, model: item.model ?? null,
    stream_kind: item.kind === 'job' ? 'log' : null, stream: [],
    command: item.kind === 'job' ? `bash ${item.name}.sh` : null,
    log: item.last_line ? [item.last_line] : [] }
}
export async function stopTaskWorker(..._args: any[]): Promise<any> { return { ok: true, kind: 'job' } }
export async function submitSecret(..._args: any[]): Promise<any> { return {} }
export async function subscribePush(..._args: any[]): Promise<any> { return {} }
export async function suggestOrgAppChange(..._args: any[]): Promise<any> { return {} }
export async function switchAccount(..._args: any[]): Promise<any> { return {} }
export async function toggleSkill(..._args: any[]): Promise<any> { return {} }
export async function ttsAudioUrl(..._args: any[]): Promise<any> { return {} }
export async function ttsSpeech(..._args: any[]): Promise<any> { return { url: '' } }
export async function unarchiveInboxMessage(..._args: any[]): Promise<any> { return {} }
export async function unshareAttachmentPublic(..._args: any[]): Promise<any> { return {} }
export async function unshareOrgApp(..._args: any[]): Promise<any> { return {} }
export async function unshareOrgAppGroup(..._args: any[]): Promise<any> { return {} }
export async function updateDraft(..._args: any[]): Promise<any> { return {} }
export async function updateOrgApp(..._args: any[]): Promise<any> { return {} }
export async function updateReminder(..._args: any[]): Promise<any> { return {} }
export async function updateSettings(..._args: any[]): Promise<any> { return {} }
export async function updateSkill(..._args: any[]): Promise<any> { return {} }
export async function updateVaultEntry(..._args: any[]): Promise<any> { return {} }
export async function verifyConnect(..._args: any[]): Promise<any> { return {} }
export async function withdrawChangeRequest(..._args: any[]): Promise<any> { return {} }
export async function getGuestLinksEnabled(..._args: any[]): Promise<any> { return {} }
export async function getVoiceOpenCards(..._args: any[]): Promise<any> { return {} }
export async function listMyPhoneNumbers(..._args: any[]): Promise<any> { return {} }
export async function registerMyPhoneNumber(..._args: any[]): Promise<any> { return {} }
export async function removeMyPhoneNumber(..._args: any[]): Promise<any> { return {} }
export async function revokeGuestLink(..._args: any[]): Promise<any> { return {} }
export async function setGuestLinksEnabled(..._args: any[]): Promise<any> { return {} }
export async function verifyMyPhoneNumber(..._args: any[]): Promise<any> { return {} }
export const NOTIFICATION_KINDS = ['approval', 'reminder', 'blocked', 'mention'] as const

// --- exports lib/api gained since the stub was written ---
export type FeedbackSummary = any
export type TtsSpeech = any
export async function ttsSpeechFirst(..._a: any[]): Promise<any> { return {} }
export type HandsFreeIntent = any
export async function postHandsFreeIntent(..._a: any[]): Promise<any> { return {} }
export async function sendTestPush(..._a: any[]): Promise<any> { return {} }
export type AutoShipHold = any
export const PANE_PIN_ID = 'pane'
export function messagePinId(rowId: number | string): string { return `msg:${rowId}` }
export async function getCard(..._a: any[]): Promise<any> { return {} }
export async function editMessage(..._a: any[]): Promise<any> { return {} }
export async function fetchEditedMessages(..._a: any[]): Promise<any> { return { messages: [], edited: [] } }
export async function setMessageFeedback(..._a: any[]): Promise<any> { return {} }
export type TaskWorkers = any
export type TaskNoAccess = any
export type ThreadAccessRequest = any
export function taskNoAccessOf(_e: unknown): any { return null }
export async function requestThreadAccess(..._a: any[]): Promise<any> { return {} }
export async function decideAccessRequest(..._a: any[]): Promise<any> { return {} }
export async function addVaultSite(..._a: any[]): Promise<any> { return {} }
export type PanePilotResult = any
export async function runPanePilot(..._a: any[]): Promise<any> { return {} }
export type VaultShares = any
export type VaultShareTarget = any
export async function getVaultShares(..._a: any[]): Promise<any> { return {} }
export async function shareVaultEntry(..._a: any[]): Promise<any> { return {} }
export async function unshareVaultEntry(..._a: any[]): Promise<any> { return {} }
export type VaultOtp = any
export async function fetchVaultOtp(..._a: any[]): Promise<any> { return {} }
export type NotificationQuery = any
export type NeoInstallProgress = any
export type NeoOsPatchProblem = any
export type NeoOsPatch = any
export type NeoOsDaily = any
export type NeoOsSchedule = any
export async function applyNeoOsSecurity(..._a: any[]): Promise<any> { return {} }
export async function putNeoOsSchedule(..._a: any[]): Promise<any> { return {} }
export async function rebootNeoServer(..._a: any[]): Promise<any> { return {} }
export type NeoLiveCommit = any
export type NeoReleaseChange = any
export type NeoSinceBeta = any
export type NeoDesktopStatus = any
export async function syncNeoDesktop(..._a: any[]): Promise<any> { return {} }
export type NeoReleaseCadence = any
export type NeoReleaseSoak = any
export type NeoAutoReleaseEvent = any
export type NeoAutoRelease = any
export async function getNeoAutoRelease(..._a: any[]): Promise<any> { return {} }
export async function putNeoAutoRelease(..._a: any[]): Promise<any> { return {} }
export type AppAskThread = any
export async function askNeoAboutApp(..._a: any[]): Promise<any> { return {} }
export type AutoShipState = any
export type AutoShipQueueCard = any
export async function getAutoShip(..._a: any[]): Promise<any> { return {} }
export async function setAutoShip(..._a: any[]): Promise<any> { return {} }
export type PhoenixMoment = any
export type PhoenixLink = any
export type PhoenixHealth = any
// `?phoenix` = the owner's Phoenix button is in the header (as on a real
// owner's thread), so header-fit checks see every control at phone width.
export async function getPhoenixHealth(..._a: any[]): Promise<any> {
  const on = typeof window !== 'undefined' && new URLSearchParams(window.location.search).has('phoenix')
  return on ? { can_phoenix: true, score: 80, poor: false, reasons: [], successor: null, parent: null } : {}
}
export type PhoenixResult = any
export async function phoenixTask(..._a: any[]): Promise<any> { return {} }
export type PhoenixStage = any
export type PhoenixJob = any
export async function startPhoenixJob(..._a: any[]): Promise<any> { return {} }
export async function getPhoenixJob(..._a: any[]): Promise<any> { return {} }

// Text messaging: a registration still in progress.
export type SmsState = any
export type SmsQuote = any
export type SmsStatus = any
const SMS_QUOTE = {
  currency: 'USD',
  one_time: [
    { id: 'brand_registration', label: 'Brand registration (The Campaign Registry), Low-Volume Standard brand', usd: 4.5, kind: 'one_time' },
    { id: 'campaign_vetting', label: 'Campaign vetting, per submission', usd: 15, kind: 'one_time' },
  ],
  monthly: [{ id: 'campaign_monthly', label: 'Low-volume mixed campaign', usd: 1.5, kind: 'monthly' }],
  usage: [{ id: 'per_message', label: 'Each SMS segment sent or received (plus carrier pass-through fees)', usd: 0.0083, kind: 'per_message' }],
  one_time_total: 19.5, monthly_total: 1.5,
  not_charged: "Secondary vetting ($41.50) is skipped: a Low-Volume Standard brand doesn't need it. The phone number itself ($1.15/month) is already being paid for voice.",
  source: "Twilio's published fees (not readable from Twilio's API)", read_on: '2026-12-20',
  sources: ['https://www.twilio.com/docs/trust-hub/registrations/a2p-10dlc-brand', 'https://support.twilio.com/hc/en-us/articles/1260803965530', 'https://www.twilio.com/en-us/sms/pricing/us'],
}
export async function getSmsStatus(_signal?: AbortSignal) {
  return {
    ok: true, state: 'needs_registration', number: '+12025550142', webhook_url: '', quote: SMS_QUOTE,
    request_id: '', brand_status: '', campaign_status: '', reason: '', error: '', replies_enabled: false,
    can_manage: true, missing: [{ key: 'sms_ein', label: 'EIN (US Tax ID)' }], ein_on_file: false,
  }
}
export async function turnOnSms(_f?: Record<string, string>) { return getSmsStatus() }
