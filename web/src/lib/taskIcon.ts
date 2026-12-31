/**
 * Auto task icons — a thematically-relevant emoji per task, Notion-style.
 *
 * `taskIcon(title, ...rest)` is deterministic. Three rules, each of which
 * exists because the naive version got a real thread wrong:
 *
 *  1. THE TITLE DECIDES. The title is the thread's sticky identity; a summary
 *     is rewritten every turn and the chat header passes 40 message bodies.
 *     Scoring them together made an Apple-enrollment thread a 🚀 the day it
 *     happened to discuss shipping ("it should be the apple
 *     icon for this thread no?"). So the later parts are consulted ONLY when
 *     the title matches nothing at all.
 *  2. A PROPER NOUN IS THE SUBJECT. A thread named for a platform is about
 *     that platform, so entity keywords (below) count double. The old table
 *     held no proper nouns whatsoever, so "Apple Developer Enrollment" matched
 *     no rule and fell through to the hashed palette — a wand.
 *  3. WHOLE WORDS, BOTH ENDS. The matcher used to anchor only the front
 *     (/\bcar/), so "card" scored as 'car' and a thread about draft cards
 *     showed 🚗. Boundaries are now required at both ends, with a small
 *     plural/participle suffix group so 'fix' still matches "fixes".
 *
 * Within a tier the theme with the most keyword hits wins; ties break toward
 * the earliest (most prominent) mention, then rule order. Falls back to a
 * stable hashed palette so every task still gets a distinct, pleasant glyph.
 */

/** Proper nouns: companies, platforms, products. These COUNT DOUBLE — being
 *  named in the title is the strongest subject signal a thread has. Keep this
 *  list to entities with an honest, unambiguous glyph; a wrong-but-confident
 *  icon is worse than a hashed one. */
const ENTITIES: { icon: string; keywords: string[] }[] = [
  { icon: '🍎', keywords: ['apple', 'ios', 'iphone', 'ipad', 'macos', 'app store', 'testflight', 'xcode'] },
  { icon: '🤖', keywords: ['android', 'play store', 'google play'] },
  { icon: '🐙', keywords: ['github', 'gitlab'] },
  { icon: '💬', keywords: ['slack', 'imessage', 'whatsapp'] },
  { icon: '☁️', keywords: ['aws', 'azure', 'gcp', 'cloudflare', 'cloud run'] },
  { icon: '📓', keywords: ['notion'] },
  { icon: '🎬', keywords: ['youtube'] },
]

/** Theme → keywords. Order only breaks ties (same earliest position). */
const RULES: { icon: string; keywords: string[] }[] = [
  // hobbies / activities / life — these are often the real subject and were
  // previously swallowed by generic words like "email".
  { icon: '⛵', keywords: ['sailing', 'sail', 'boat', 'yacht', 'regatta'] },
  { icon: '🏌️', keywords: ['golf', 'tee time'] },
  { icon: '🎾', keywords: ['tennis', 'pickleball', 'padel'] },
  { icon: '🏋️', keywords: ['gym', 'workout', 'training session', 'fitness', 'lift'] },
  { icon: '🏃', keywords: ['running', 'marathon', '5k', 'jog'] },
  { icon: '⚽', keywords: ['soccer', 'football', 'basketball', 'game night'] },
  { icon: '🎵', keywords: ['music', 'concert', 'song', 'playlist', 'band', 'gig'] },
  { icon: '🍽️', keywords: ['dinner', 'lunch', 'restaurant', 'reservation', 'brunch', 'coffee with', 'drinks with'] },
  { icon: '🎂', keywords: ['birthday', 'anniversary', 'party', 'celebration'] },
  { icon: '🏥', keywords: ['doctor', 'dentist', 'appointment', 'medical', 'health'] },
  { icon: '🏡', keywords: ['house', 'home repair', 'apartment', 'rent', 'mortgage', 'realtor', 'moving'] },
  { icon: '🚗', keywords: ['car', 'oil change', 'mechanic', 'dmv', 'registration renewal'] },
  // work themes
  { icon: '🖥️', keywords: ['devops', 'server', 'infrastructure', 'kubernetes', 'docker', 'sysadmin', 'ops team', 'ci/cd', 'uptime', 'on-call', 'oncall'] },
  { icon: '🏫', keywords: ['school', 'district', 'campus', 'classroom', 'k-12', 'k12', 'facility'] },
  { icon: '🎓', keywords: ['education', 'educate', 'university', 'student', 'learning', 'edtech', 'curriculum', 'training'] },
  { icon: '🔄', keywords: ['standup', 'stand up', 'stand-up', 'syncup', 'sync up', 'sync-up', 'scrum', 'check-in', 'checkin', 'daily sync', 'touchbase', 'touch base'] },
  { icon: '💰', keywords: ['invoice', 'payment', 'budget', 'expense', 'finance', 'revenue', 'pricing', 'quickbooks', 'billing', 'refund', 'payroll'] },
  { icon: '📊', keywords: ['report', 'metrics', 'analytics', 'dashboard', 'forecast', 'kpi', 'chart'] },
  { icon: '📅', keywords: ['meeting', 'calendar', 'schedule', 'invite', 'reschedule', 'standup', 'availability', 'book a', 'sync up'] },
  { icon: '📞', keywords: ['call', 'phone', 'dial', 'voicemail'] },
  { icon: '🚀', keywords: ['deploy', 'launch', 'ship', 'release', 'rollout', 'go live', 'production'] },
  { icon: '🐛', keywords: ['bug', 'fix', 'error', 'crash', 'broken', 'debug', 'failing', 'regression', 'hotfix'] },
  { icon: '💻', keywords: ['code', 'refactor', 'pull request', 'merge', 'commit', 'api', 'backend', 'frontend', 'repo', 'deploy', 'endpoint'] },
  { icon: '🎨', keywords: ['design', 'figma', 'mockup', 'logo', 'brand', 'icon', 'layout', 'wireframe'] },
  { icon: '📝', keywords: ['write', 'draft', 'doc', 'document', 'notes', 'blog', 'copy', 'article', 'spec', 'proposal'] },
  { icon: '🔍', keywords: ['research', 'investigate', 'find out', 'look into', 'explore', 'analyze', 'compare', 'evaluate'] },
  { icon: '🤝', keywords: ['hire', 'hiring', 'candidate', 'interview', 'recruit', 'onboard', 'offer letter'] },
  { icon: '📣', keywords: ['marketing', 'campaign', 'announce', 'newsletter', 'social', 'press'] },
  { icon: '💼', keywords: ['sales', 'deal', 'lead', 'prospect', 'pipeline', 'hubspot', 'crm', 'contract', 'close out', 'quote'] },
  { icon: '⚖️', keywords: ['legal', 'terms', 'privacy', 'compliance', 'policy', 'agreement', 'nda', 'contract'] },
  { icon: '🔒', keywords: ['security', 'auth', 'password', 'token', 'credential', 'permission', 'access', 'vulnerab'] },
  // travel destinations — win over generic ✈️ travel so a place-specific
  // thread shows its region, not just a plane.
  { icon: '🇮🇳', keywords: ['pune', 'india', 'mumbai', 'delhi', 'bangalore', 'bengaluru', 'hyderabad', 'chennai', 'kolkata'] },
  { icon: '🌍', keywords: ['world tour', 'around the world'] },
  { icon: '✈️', keywords: ['travel', 'flight', 'trip', 'hotel', 'itinerary', 'book travel', 'tour', 'packing', 'passport', 'visa'] },
  { icon: '🛠️', keywords: ['setup', 'configure', 'install', 'migrate', 'infra', 'server', 'pipeline', 'dns'] },
  { icon: '📁', keywords: ['file', 'folder', 'drive', 'upload', 'organize', 'sharepoint', 'attachment'] },
  { icon: '✅', keywords: ['task', 'todo', 'checklist', 'action item', 'clickup', 'remind'] },
  { icon: '💡', keywords: ['idea', 'brainstorm', 'plan', 'strategy', 'roadmap'] },
  // generic comms — LAST so a real subject elsewhere in the sentence wins
  { icon: '✉️', keywords: ['email', 'reply', 'replies', 'inbox', 'follow up', 'follow-up', 'outreach', 'respond to', 'send a note'] },
  { icon: '❓', keywords: ['question', 'how do', 'what is', 'help with', 'explain'] },
]

const PALETTE = [
  '🟣', '🔵', '🟢', '🟡', '🟠', '🔴',
  '✨', '🌱', '🧩', '📌', '🗂️', '🪄',
  '🎯', '🧠', '⭐', '🔔', '📎', '🌀',
]

function hash(s: string): number {
  let h = 0
  for (let i = 0; i < s.length; i++) {
    h = (h << 5) - h + s.charCodeAt(i)
    h |= 0
  }
  return Math.abs(h)
}

function escapeRe(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

/** How many times a theme's keywords appear + where the first one is. The
 *  count is what makes the icon sharpen with more context: with just a title
 *  every theme scores ~once (earliest position breaks the tie), but over a
 *  longer text the most-discussed theme accumulates the most hits and wins.
 *
 *  Boundaries are required at BOTH ends. /\bcar/ alone matched "card", so a
 *  thread about draft cards scored as a car; the suffix group keeps the
 *  stemming that prefix-matching was there for ('fix' -> "fixes", "fixing")
 *  without letting a keyword swallow an unrelated longer word. A bare 'd' is
 *  deliberately NOT in the group — that is what re-admits car/card. */
const STEM = '(?:s|es|ed|ing|ers?)?'

function scoreRule(text: string, keywords: string[]): { count: number; pos: number } {
  let count = 0
  let pos = Infinity
  for (const kw of keywords) {
    const body = escapeRe(kw) + STEM
    const matches = text.match(new RegExp(`\\b${body}\\b`, 'gi'))
    if (matches) {
      count += matches.length
      const first = text.search(new RegExp(`\\b${body}\\b`, 'i'))
      if (first >= 0 && first < pos) pos = first
    }
  }
  return { count, pos }
}

/**
 * Coarse category of a task, derived from the SAME icon logic the list renders
 * with, so a Home stat-tile filter ("drafts" / "meetings") matches exactly what
 * the row shows. The task-list payload carries no explicit draft/meeting flag,
 * so the deterministic `taskIcon` glyph is the most reliable frontend signal.
 *
 *  - 'drafts'   → email/reply/draft/write themes (✉️ / 📝) — the things the
 *                 "Drafts pending" tile counts (a draft awaiting review).
 *  - 'meetings' → calendar/meeting/call themes (📅 / 📞).
 */
export type TaskCategory = 'drafts' | 'meetings' | null

const DRAFT_ICONS = new Set(['✉️', '📝'])
const MEETING_ICONS = new Set(['📅', '📞'])

export function taskCategory(...parts: (string | null | undefined)[]): TaskCategory {
  const icon = taskIcon(...parts)
  if (MEETING_ICONS.has(icon)) return 'meetings'
  if (DRAFT_ICONS.has(icon)) return 'drafts'
  return null
}

/** Best theme for one blob of text, or null when nothing matched. Entity hits
 *  count double, so a platform named in the text beats a single generic theme
 *  word but still loses to a theme the text is genuinely full of. */
function bestFor(text: string): string | null {
  let bestIcon: string | null = null
  let bestCount = 0
  let bestPos = Infinity
  const tiers: { rules: { icon: string; keywords: string[] }[]; weight: number }[] = [
    { rules: ENTITIES, weight: 2 },
    { rules: RULES, weight: 1 },
  ]
  for (const tier of tiers) {
    for (const rule of tier.rules) {
      const { count, pos } = scoreRule(text, rule.keywords)
      if (count === 0) continue
      const weighted = count * tier.weight
      if (weighted > bestCount || (weighted === bestCount && pos < bestPos)) {
        bestCount = weighted
        bestPos = pos
        bestIcon = rule.icon
      }
    }
  }
  return bestIcon
}

/**
 * Pick an icon for a task. `parts[0]` is the TITLE and decides on its own
 * whenever it names anything at all; the rest (summary, conversation) are a
 * fallback for an untitled or wholly generic thread, never a vote against it.
 */
export function taskIcon(...parts: (string | null | undefined)[]): string {
  const clean = parts.map(p => (p || '').toLowerCase().trim()).filter(Boolean)
  const title = clean[0]
  if (title) {
    const fromTitle = bestFor(title)
    if (fromTitle) return fromTitle
  }
  const rest = clean.slice(1).join(' ')
  if (rest) {
    const fromRest = bestFor(rest)
    if (fromRest) return fromRest
  }
  return PALETTE[hash(parts.find(Boolean) || 'echo') % PALETTE.length]
}
