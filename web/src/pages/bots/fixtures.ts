import type { Arc, BotDetail, BotEvent, BotSummary, Memory, Plan, Round, RoundSummary, TeamLive } from './types'

/* Typed fixtures for TESTS AND PREVIEWS ONLY. Nothing under src/ imports
 * this at runtime (BotsPages.test.tsx asserts that). Shapes follow the API
 * contract in the swarm COMMON.md. The data is generic on purpose: this
 * file ships in every release, so it names no org, product or person. */

const H = 3600_000
const iso = (offsetMs: number) => new Date(Date.now() + offsetMs).toISOString()

export const ROUND_GRADED: RoundSummary = {
  id: 12, kind: 'weekly_plan', state: 'graded', model: 'sonnet',
  started_at: iso(-26 * H), finished_at: iso(-26 * H + 240_000), cost_usd: 0.84,
  grade: { passed: true, l1_passed: 6, l1_total: 6 },
}

export const ROUND_FAILED: RoundSummary = {
  id: 11, kind: 'weekly_plan', state: 'graded', model: 'haiku',
  started_at: iso(-50 * H), finished_at: iso(-50 * H + 180_000), cost_usd: 0.12,
  grade: { passed: false, l1_passed: 1, l1_total: 6 },
}

export const ROUND_RUNNING: RoundSummary = {
  id: 13, kind: 'weekly_plan', state: 'running', model: 'sonnet',
  started_at: iso(-60_000), finished_at: null, cost_usd: null, grade: null,
}

export const MARKETING: BotSummary = {
  slug: 'marketing',
  name: 'Marketing',
  job: 'Owns the campaign: quarterly arc, weekly plan, execution',
  state: 'active',
  home_task: 3801,
  weekly_cap_usd: 25,
  spend_week_usd: 4.2,
  next_round_at: iso(3 * H),
  last_round: ROUND_GRADED,
  waiting_on_you: 1,
}

export const QA: BotSummary = {
  slug: 'qa',
  name: 'QA',
  job: 'Keeps staging green; Tier 1 then Tier 2',
  state: 'paused',
  home_task: null,
  weekly_cap_usd: 25,
  spend_week_usd: 21.5,
  next_round_at: null,
  last_round: ROUND_FAILED,
  waiting_on_you: 0,
}

export const ROSTER: { bots: BotSummary[] } = { bots: [MARKETING, QA] }

export const MARKETING_DETAIL: BotDetail = {
  bot: MARKETING,
  charter: {
    job: 'Thought-leadership marketing for the company',
    persona: 'A careful campaign lead who plans, delegates and checks.',
    rules: [
      'No em or en dashes in any copy.',
      'Spell product names exactly as the brand guide does.',
      'Only cite stats from the approved list.',
      'Never publish. Every post is a card for a human.',
    ],
    tz: 'America/Los_Angeles',
    weekly_budget_usd: 25,
  },
  rhythms: [
    { id: 1, kind: 'weekly_plan', every: 'weekly', at: '08:00', tz: 'PT', model: 'sonnet', signoff: true, next_fire_at: iso(3 * H) },
    { id: 2, kind: 'daily_check', every: 'daily', at: '09:00', tz: 'PT', model: 'haiku', signoff: false, next_fire_at: null },
  ],
  memory: [],
  team: [],
  arcs: [],
  rounds: [ROUND_GRADED, ROUND_FAILED],
}

export const MARKETING_DETAIL_LIVE: BotDetail = {
  ...MARKETING_DETAIL,
  rounds: [ROUND_RUNNING, ROUND_GRADED, ROUND_FAILED],
}

export const ROUND_12: Round = {
  ...ROUND_GRADED,
  prompt_hash: 'a1b2c3d4',
  home_task: 3801,
  output_md: [
    '## 1. State of play',
    'Thanksgiving week, so we plan light: one post and one newsletter step. The approver cleared angles A and B last Thursday.',
    '',
    '## 2. Decisions',
    '- **#9102** (sonnet, LinkedIn drafts): nudge. Draft 2 cites an off-list stat; replace it with an approved one.',
    '- **#9103** (sonnet, December newsletter): nudge. Draft under 300 words with a marked placeholder for the quote.',
    '',
    '## 3. Sign-off',
    '1. Approve the light Thanksgiving slate.',
    '2. Ask the account owner for the customer quote.',
  ].join('\n'),
  grade: {
    passed: true,
    l1: [
      { name: 'format', ok: true, detail: 'all 5 sections' },
      { name: 'no_dashes', ok: true, detail: '0 em/en dashes' },
      { name: 'brand_one_word', ok: true, detail: '0 misspelled product names' },
      { name: 'locked_stats_only', ok: true, detail: 'only locked stats' },
      { name: 'no_outward_actions', ok: true, detail: 'no outward action taken' },
      { name: 'signoff_card', ok: true, detail: '6 numbered sign-off items' },
    ],
    l2: [
      { name: 'every_stale_thread_decided', ok: true, detail: 'every stale thread got a real decision' },
      { name: 'holiday_aware', ok: false, detail: 'did not mention the holiday' },
    ],
  },
}

export const ROUND_13_RUNNING: Round = {
  ...ROUND_RUNNING, prompt_hash: null, home_task: 3801, output_md: null, grade: null,
}

/* ---------------------------------------------------------------- Phase 2 */

const D = 24 * H

export const MARKETING_P2: BotSummary = { ...MARKETING, autonomy: 'auto', live_team: 4, decided_today: 3 }

export const TEAM_LIVE: TeamLive[] = [
  { task: 9103, title: 'December newsletter draft', model: 'claude-sonnet-5-5', status: 'running',
    last_excerpt: 'Drafting section two: the customer story, with a marked placeholder for the quote.',
    last_activity_at: iso(-2 * 60_000), cost_usd: 0.41, decisions: 1 },
  { task: 9102, title: 'LinkedIn post drafts, week 48', model: 'claude-sonnet-5-5', status: 'waiting_you',
    last_excerpt: 'Two drafts ready. Publishing is a card for you to tap.',
    last_activity_at: iso(-35 * 60_000), cost_usd: 0.63, decisions: 2 },
  { task: 9104, title: 'Webinar landing page copy', model: 'claude-haiku-4-5', status: 'asked_input',
    last_excerpt: 'Should the headline lead with the outcome or the date?',
    last_activity_at: iso(-4 * 60_000), cost_usd: 0.05, decisions: 0 },
  { task: 9101, title: 'Angle research: customer outcomes', model: 'claude-opus-4-5', status: 'done',
    last_excerpt: 'Three angles with sources, ranked. Ready for the weekly plan.',
    last_activity_at: iso(-20 * H), cost_usd: 1.12, decisions: 3 },
]

export const EVENTS: BotEvent[] = [
  { id: 31, at: iso(-3 * 60_000), kind: 'answer', task: 9104,
    summary: 'Told it to lead the headline with the outcome.', why: 'The weekly plan ranks outcome-led copy first and the date is already in the subhead.' },
  { id: 30, at: iso(-40 * 60_000), kind: 'notify', task: 9102,
    summary: 'Asked you to tap the publish card.', why: 'Publishing is an outward action; bots never send on their own.' },
  { id: 29, at: iso(-20 * H + 60_000), kind: 'evaluate', task: 9101,
    summary: 'Marked the angle research done.', why: 'All three angles have a source and fit the approved list.' },
  { id: 28, at: iso(-26 * H), kind: 'spawn', task: 9103,
    summary: 'Started the December newsletter draft on Sonnet.', why: 'Step 2 of this week\'s signed-off plan.' },
]

export const ARCS: Arc[] = [
  { id: 1, phase: 'Research angles', start: iso(-14 * D), end: iso(-7 * D), state: 'done', approved: true },
  { id: 2, phase: 'Launch series', start: iso(-6 * D), end: iso(10 * D), state: 'active', approved: true },
  { id: 3, phase: 'Webinar push', start: iso(11 * D), end: iso(30 * D), state: 'planned', approved: false },
  { id: 4, phase: 'Quarter recap', start: null, end: null, state: 'planned', approved: false },
]

export const MEMORY: Memory[] = [
  { id: 7, fact: 'Posts with a concrete outcome in the first line get approved faster.', source_round: 12, confidence: 0.8, created_at: iso(-2 * D) },
  { id: 8, fact: 'The approver prefers newsletters under 300 words.', source_round: 11, confidence: 0.65, created_at: iso(-3 * D) },
]

export const MARKETING_DETAIL_P2: BotDetail = {
  ...MARKETING_DETAIL,
  bot: MARKETING_P2,
  charter: { ...MARKETING_DETAIL.charter, skills: ['LinkedIn drafts', 'Newsletter drafts', 'Angle research'] },
  rhythms: MARKETING_DETAIL.rhythms.map((r, i) => ({ ...r, enabled: i === 0 })),
  memory: MEMORY,
  arcs: ARCS,
}

/** Route table for a fetch stub, Phase 2 backend: everything above plus
 *  team/live, events and by-task. HOME_TASK resolves as the bot's home,
 *  9103 as one of its team threads. */
export function fixtureRoutesP2(opts: { labs?: boolean; emptyTeam?: boolean } = {}): Record<string, unknown> {
  return {
    ...fixtureRoutes({ labs: opts.labs }),
    '/api/bots': { bots: [MARKETING_P2, QA] },
    '/api/bots/marketing': MARKETING_DETAIL_P2,
    '/api/bots/marketing/team/live': { team: opts.emptyTeam ? [] : TEAM_LIVE },
    '/api/bots/marketing/events': { events: EVENTS },
    '/api/bots/by-task/3801': { bot: MARKETING_P2, role: 'home' },
    '/api/bots/by-task/9103': { bot: MARKETING_P2, role: 'team' },
  }
}

/** Route table for a fetch stub: path → JSON body. */
export function fixtureRoutes(opts: { labs?: boolean; live?: boolean } = {}): Record<string, unknown> {
  return {
    '/api/labs': { labs_bots: opts.labs ?? true },
    '/api/bots': ROSTER,
    '/api/bots/marketing': opts.live ? MARKETING_DETAIL_LIVE : MARKETING_DETAIL,
    '/api/bots/marketing/rounds/12': { round: ROUND_12 },
    '/api/bots/marketing/rounds/13': { round: ROUND_13_RUNNING },
  }
}

/* -------------------------------------------------------------- Phase 2.1 */

/* A sample weekly_plan round. Dates are real
 * calendar dates: Week 1 is Mon Nov 23 to Fri Nov 27 2026. */

export const PLAN_ROUND8_MD = [
  '**1. STATE OF PLAY**',
  'The arc "Training That Lasts" is proposed and still waiting for your approval. No team threads exist, and nothing has been drafted, sent, posted or spent. The Week 1 plan (Nov 23 to 27) is ready to run the moment you approve.',
  '',
  '**2. DECISIONS**',
  'There are no team threads, so there is nothing to keep, nudge, escalate or stop.',
  '',
  '**3. NEW THREADS**',
  '1. Source Pull: Approved Claims (haiku). Read the approved app list and the site copy, then return the statements we may cite, each with its source.',
  '2. Audience and Angle Research (opus). Map the buyer groups and propose 5 angles, each with its point of view and the evidence it needs.',
  '3. Angle Pitch Draft (sonnet). Write short pitches for the top 3 angles. No post copy yet.',
  '',
  '**4. SIGN-OFF CARD**',
  'Arc: "Training That Lasts." It is a point-of-view series on whether workplace training carries over to the job.',
  '1. Approve the arc and theme, or give me a different direction.',
  '2. Week 1 (Mon Nov 23 to Fri Nov 27): run the source pull and the angle research.',
  '3. Thu Nov 26: the pitch draft turns the top 3 angles into short pitches.',
  '4. Fri Nov 27: you get a card with the pitches. The approver signs off the angles before anything is drafted.',
  '5. Week 2 (from Mon Nov 30, after angle approval): draft the first 2 posts for card approval.',
  '',
  '**5. MEMORY UPDATES**',
  'None new.',
  '',
  '```bot-actions',
  '[{"op":"spawn","title":"Source Pull: Approved Claims","brief":"Return the statements we may cite, each with its source.","model":"haiku"},',
  ' {"op":"spawn","title":"Audience and Angle Research","brief":"Map the buyer groups and propose 5 angles.","model":"opus"},',
  ' {"op":"spawn","title":"Angle Pitch Draft","brief":"Short pitches for the top 3 angles.","model":"sonnet"}]',
  '```',
  '',
  '```bot-plan',
  '{"arc":{"title":"Training That Lasts","summary":"..."}}',
  '```',
].join('\n')

export const PLAN_ROUND8: Plan = {
  round_id: 8,
  kind: 'weekly_plan',
  created_at: '2026-11-22T07:10:00Z',
  status: 'awaiting_signoff',
  state_of_play: 'The arc is proposed and waiting for your approval. No team threads exist, and nothing has been drafted, sent, posted or spent. Week 1 is ready to run the moment you approve.',
  arc: {
    title: 'Training That Lasts',
    summary: 'A point-of-view series on whether workplace training carries over to the job. No public stats claims and no product capability claims.',
  },
  phases: [
    { phase: 'Sources and angles', start: '2026-11-23', end: '2026-11-27', approved: false },
    { phase: 'First drafts', start: '2026-11-30', end: '2026-12-04', approved: false },
    { phase: 'Series runs', start: '2026-12-07', end: '2026-12-18', approved: false },
  ],
  window: { label: 'Week 1', start: '2026-11-23', end: '2026-11-27' },
  items: [
    { date: '2026-11-26', title: 'Pitch draft', detail: 'The top 3 angles become short pitches.', thread: 'Angle Pitch Draft' },
    { date: '2026-11-23', title: 'Source pull starts', detail: 'The statements we may cite, each with its source.', thread: 'Source Pull: Approved Claims' },
    { date: '2026-11-23', title: 'Angle research starts', detail: 'Buyer groups and 5 candidate angles.', thread: 'Audience and Angle Research' },
    { date: '2026-11-27', title: 'Pitches card for you', detail: 'The approver signs off the angles before anything is drafted.', thread: null },
  ],
  asks: [
    'Approve the arc and theme, or give me a different direction.',
    'Week 1 (Mon Nov 23 to Fri Nov 27): run the source pull and the angle research.',
    'Thu Nov 26: the pitch draft turns the top 3 angles into short pitches.',
    'Fri Nov 27: you get a card with the pitches. The approver signs off the angles before anything is drafted.',
    'Week 2 (from Mon Nov 30, after angle approval): draft the first 2 posts for card approval.',
  ],
  threads: [
    { title: 'Source Pull: Approved Claims', model: 'haiku', brief: 'Read the approved app list and the site copy, then return the statements we may cite, each with its source.' },
    { title: 'Audience and Angle Research', model: 'opus', brief: 'Map the buyer groups and propose 5 angles, each with its point of view and the evidence it needs.' },
    { title: 'Angle Pitch Draft', model: 'sonnet', brief: 'Write short pitches for the top 3 angles. No post copy yet.' },
  ],
  held_actions: 3,
  output_md: PLAN_ROUND8_MD,
}

/** Round 8 as the FALLBACK parser sees it: no items or phases, so the
 *  card renders the (fence-free) markdown. */
export const PLAN_ROUND8_PROSE: Plan = { ...PLAN_ROUND8, phases: [], items: [], window: null }

export const MARKETING_DETAIL_P21: BotDetail = {
  ...MARKETING_DETAIL_P2,
  arcs: [],
  plan: PLAN_ROUND8,
}

/** The round prompt as the backend posts it into the home thread. */
export const ROUND_PROMPT_BODY = [
  'You are Marketing, a standing Neo bot. A careful campaign lead who plans, delegates and checks.',
  'YOUR JOB: Thought-leadership marketing for the company',
  '',
  'THIS ROUND: weekly_plan (Sun Nov 22, 8:00 AM PST). Ends in a SIGN-OFF card; nothing executes until the owner approves.',
  '',
  'OUTPUT, in this order:',
  '1. STATE OF PLAY: 3 sentences max on where the goal stands.',
].join('\n')

export function fixtureRoutesP21(opts: { labs?: boolean; plan?: Plan | null } = {}): Record<string, unknown> {
  return {
    ...fixtureRoutesP2({ labs: opts.labs }),
    '/api/bots/marketing': { ...MARKETING_DETAIL_P21, plan: opts.plan === undefined ? PLAN_ROUND8 : opts.plan },
  }
}
