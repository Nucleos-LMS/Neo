/**
 * SETTINGS SEARCH (Avery: "lets add a Settings searchbar too. many
 * features now, which can search all settings").
 *
 * One row per setting a person can look for. `find` is the exact visible text
 * of that setting's heading or row label: picking a result opens the pane and
 * SettingsLayout scrolls to the element whose text equals it, then flashes
 * it. A row whose `find` no longer exists still lands on the right pane, so a
 * renamed label degrades to "opens the pane", never to a dead result.
 *
 * Adding a setting? Add a row here. settingsSearch.test.ts checks every row
 * points at a real pane.
 */
import { groupsForRole, type PaneDef } from './panes'

export type SettingEntry = {
  /** Pane slug under /settings. */
  pane: string
  title: string
  /** One line shown under the title in results. */
  desc?: string
  /** Extra words people might type. */
  keywords?: string
  /** Visible label to scroll to on the pane. Defaults to `title`. */
  find?: string
}

export const SETTING_ENTRIES: SettingEntry[] = [
  // General
  { pane: 'general', title: 'Start page', desc: 'Where Neo opens when you launch the app', keywords: 'home landing default tab open launch' },
  { pane: 'general', title: 'Appearance', desc: 'Light, dark or system theme', keywords: 'theme dark mode light mode colors' },
  { pane: 'general', title: 'Phone', desc: 'Your Neo number and how Neo reaches you', keywords: 'call calling number voice twilio' },
  { pane: 'general', title: 'Hands-free voice', desc: 'Talk to Neo in a thread', keywords: 'voice speech mic microphone handsfree' },
  { pane: 'general', title: 'Alerts from other threads in hands-free', desc: 'Hear when another thread replies', keywords: 'voice announce cross-thread' },
  { pane: 'general', title: 'Auto-send in mic mode', desc: 'Dictation sends itself when you stop talking', keywords: 'dictation voice mic microphone autosend' },
  { pane: 'general', title: 'Keep listening after auto-send', desc: 'The mic re-arms after each auto-send', keywords: 'dictation voice mic microphone continuous' },
  { pane: 'general', title: 'Phone numbers', desc: 'Numbers that sign you in when you call', keywords: 'verify caller id sign in' },
  { pane: 'general', title: 'App tour', desc: 'Replay the quick intro', keywords: 'onboarding tutorial walkthrough help' },
  { pane: 'general', title: 'AI companies', desc: 'Who Neo may send your data to, and the privacy policy', keywords: 'privacy policy permission consent share data anthropic claude openai voice withdraw' },
  { pane: 'general', title: 'Delete my account', desc: 'Remove your account and what is yours in Neo', keywords: 'close remove leave erase cancel account data privacy' },
  // Email
  { pane: 'email', title: 'Email draft confirmations', desc: 'Where Neo asks before replying-all', keywords: 'confirm approve draft slack teams web' },
  { pane: 'email', title: 'Email Cc', desc: 'Cc Neo on my drafts', keywords: 'cc neo copy follow thread monitor' },
  { pane: 'email', title: 'Email footers', desc: 'Signatures and footers on drafts', keywords: 'signature footer sign-off' },
  // Notifications
  { pane: 'notifications', title: 'Finish setting up Neo', desc: 'Setup checklist', keywords: 'setup onboarding checklist' },
  { pane: 'notifications', title: 'Notification channels', desc: 'In-app, email, Slack, Teams, iMessage', keywords: 'bell alerts notify push email slack teams imessage', find: 'Channels' },
  { pane: 'notifications', title: 'What to notify me about', desc: 'Approvals, reminders, blocked threads, mentions', keywords: 'bell alerts notify approval reminder blocked mention' },
  // Threads
  { pane: 'threads', title: 'New thread defaults', desc: 'Default model and autopilot for new threads', keywords: 'model claude opus sonnet default' },
  { pane: 'threads', title: 'Autopilot', desc: 'New threads start with the steering wheel on', keywords: 'self-driving steering wheel suggest suggestions selfdrive' },
  { pane: 'threads', title: 'Full Autopilot', desc: 'Neo sends its suggested replies as you', keywords: 'self-driving hands-free auto send steering wheel selfdrive' },
  { pane: 'threads', title: 'Rainbow road', desc: 'Rainbow behind Full Autopilot threads (off by default)', keywords: 'rainbow animation background autopilot road' },
  { pane: 'threads', title: 'Auto-ship my promotions', desc: 'Your approved promotions ship without a tap', keywords: 'autoship auto ship auto-ship promotions selfmod', find: 'Auto-ship my promotions' },
  { pane: 'threads', title: 'Thread cost', desc: 'Show the running dollar spend on threads', keywords: 'money spend price dollars cost badge' },
  { pane: 'threads', title: 'Reminders', desc: 'How fired reminders show in a thread', keywords: 'reminder alarm timer' },
  { pane: 'threads', title: 'Collapse reminders', desc: 'Fired reminders show a one-line preview', keywords: 'reminder compact hide' },
  { pane: 'threads', title: 'Contacts sources', desc: 'Where Neo looks up people', keywords: 'contacts people address book outlook hubspot google slack' },
  { pane: 'threads', title: 'Mirror threads by default', desc: 'Mirror new threads to Slack or Teams', keywords: 'mirror slack teams sync copy' },
  // Devices + desktop
  { pane: 'devices', title: 'Connected devices', desc: 'Paired desktops and browsers', keywords: 'device computer mac windows pair unpair bridge update' },
  { pane: 'devices', title: 'Get Neo on a device', desc: 'Downloads for your computers', keywords: 'download install' },
  { pane: 'desktop', title: 'Desktop app', desc: 'Neo for Mac and Windows', keywords: 'download install mac windows desktop app', find: 'Neo for Mac and Windows' },
  { pane: 'desktop', title: 'Connect the app to this Neo', desc: 'Pair the desktop app', keywords: 'pair connect desktop' },
  // Vault + seat
  { pane: 'vault', title: 'Vault', desc: 'Logins, cards and secure notes', keywords: 'password passwords credentials login card secret 2fa otp' },
  { pane: 'seat', title: 'Claude seat', desc: 'Use your own seat before the API key', keywords: 'claude anthropic subscription billing api key' },
  { pane: 'seat', title: 'Use my seat first', desc: 'Turns bill your seat before the org key', keywords: 'claude billing' },
  // Organization
  { pane: 'build', title: 'Build', desc: 'Self-improvement and build requests', keywords: 'selfmod approve ship deploy change request feature' },
  { pane: 'build', title: 'Auto-ship', desc: 'Approve and ship your waiting promotions automatically, in batches', keywords: 'autoship auto ship auto-ship promotions approve batch selfmod deploy', find: 'Auto-ship mine' },
  { pane: 'build', title: 'Run tests on GitHub Actions', desc: 'Where promotion tests run', keywords: 'ci github actions tests gate' },
  { pane: 'members', title: 'Members', desc: 'People, roles and invites', keywords: 'users people roles admin team' },
  { pane: 'members', title: 'Invite someone', desc: 'Add a person to Neo', keywords: 'invite add user member' },
  { pane: 'groups', title: 'Groups', desc: 'Teams of people you can share with', keywords: 'group team share' },
  { pane: 'access', title: 'Open access', desc: 'Who can sign in', keywords: 'sign up login access' },
  { pane: 'access', title: 'Allowed domains', desc: 'Email domains that can sign in', keywords: 'domain email allowlist' },
  { pane: 'access', title: 'App scratch space', desc: 'Storage per app', keywords: 'storage quota mb disk' },
  { pane: 'access', title: 'Guest links', desc: 'Share with people outside the org', keywords: 'guest share external link' },
  { pane: 'access', title: 'Phone callers and update records', desc: 'Refuse callers whose number cannot be confirmed, and how long update records last', keywords: 'caller id spoof phone update record expire' },
  { pane: 'storage', title: 'Storage', desc: 'Space for temporary files and what Neo deletes by itself', keywords: 'disk space full clean cleanup delete temporary files budget gb' },
  { pane: 'storage', title: 'Room for uploads', desc: 'Free space the server always keeps', keywords: 'upload refused not enough room free space disk' },
  { pane: 'approvals', title: 'Teams approvals', desc: 'Teams approval holds', keywords: 'microsoft teams approve hold' },
  { pane: 'sign-in-apps', title: 'Sign-in apps', desc: 'Set up Microsoft 365, Google and Slack once', keywords: 'microsoft office 365 outlook google gmail slack oauth client connect sign in' },
  { pane: 'models', title: 'Allowed models', desc: 'Which models the org permits', keywords: 'model claude opus sonnet haiku fable' },
  { pane: 'models', title: 'Default model for new threads', desc: 'What a new thread starts on', keywords: 'model default claude', find: 'Default for new threads' },
  { pane: 'models', title: 'Model routing', desc: 'Which model handles which work', keywords: 'model route routing', find: 'Routing' },
  { pane: 'models', title: 'Organization AI API key', desc: 'Add or replace the key the org pays through', keywords: 'anthropic claude api key billing token' },
  { pane: 'models', title: 'Spend', desc: 'Model spend for the org', keywords: 'money cost dollars usage billing' },
  { pane: 'updates', title: 'Neo updates', desc: 'Version, update channel and stats sharing', keywords: 'update upgrade version release channel', find: 'Current version' },
  { pane: 'updates', title: 'How updates install', desc: 'Update window and channel', keywords: 'update install window schedule channel' },
  { pane: 'updates', title: 'Rollbacks', desc: 'Last update result and rollbacks', keywords: 'rollback revert update history', find: 'Last result and rollbacks' },
  { pane: 'updates', title: 'Share anonymized stats', desc: 'Send usage stats to the publisher', keywords: 'telemetry stats privacy' },
  { pane: 'updates', title: 'Server security updates', desc: 'OS patches on this server', keywords: 'security patch os apt' },
  { pane: 'fleet', title: 'Fleet', desc: 'Instances that share stats', keywords: 'instances fleet publisher' },
  { pane: 'invites', title: 'Instance invites', desc: 'One-time codes that enroll a new instance', keywords: 'invite enroll instance code', find: 'Create an invite' },
  { pane: 'releases', title: 'Releases', desc: 'Cut a beta, publish to stable', keywords: 'release beta stable publish build' },
]

export type SettingHit = SettingEntry & { paneLabel: string }

const norm = (s: string) => s.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim()

/** Search the settings this person can see. Every query word must appear
 *  somewhere in the row (title, pane, description or keywords); title hits
 *  rank first. */
export function searchSettings(
  query: string,
  opts: { isAdmin: boolean; publisher: boolean },
  limit = 8,
): SettingHit[] {
  const words = norm(query).split(' ').filter(Boolean)
  if (!words.length) return []
  const visible = new Map<string, PaneDef>()
  for (const g of groupsForRole(opts.isAdmin, opts.publisher)) {
    for (const p of g.panes) visible.set(p.slug, p)
  }
  const scored: { hit: SettingHit; score: number; i: number }[] = []
  SETTING_ENTRIES.forEach((e, i) => {
    const pane = visible.get(e.pane)
    if (!pane) return
    const title = norm(e.title)
    const hay = ` ${title} ${norm(pane.label)} ${norm(e.desc ?? '')} ${norm(e.keywords ?? '')}`
    if (!words.every(w => hay.includes(w))) return
    const q = words.join(' ')
    let score = 0
    if (title === q) score += 100
    else if (title.startsWith(q)) score += 60
    else if (` ${title}`.includes(` ${q}`)) score += 40
    else if (title.includes(q)) score += 25
    score += words.filter(w => ` ${title}`.includes(` ${w}`)).length * 5
    scored.push({ hit: { ...e, paneLabel: pane.label }, score, i })
  })
  return scored
    .sort((a, b) => b.score - a.score || a.i - b.i)
    .slice(0, limit)
    .map(s => s.hit)
}

/** Where a hit navigates: its pane, carrying the label to scroll to. */
export function hitHref(h: SettingEntry): string {
  return `/settings/${h.pane}?find=${encodeURIComponent(h.find ?? h.title)}`
}

/** On a pane, find the element whose visible text IS `label` (headings and
 *  row labels), preferring headings. */
export function findSettingElement(root: ParentNode, label: string): HTMLElement | null {
  const want = norm(label)
  if (!want) return null
  const pick = (sel: string) => {
    for (const el of Array.from(root.querySelectorAll<HTMLElement>(sel))) {
      if (norm(el.textContent ?? '') === want) return el
    }
    return null
  }
  return pick('h2, h3') ?? pick('span, p, label, button')
}
