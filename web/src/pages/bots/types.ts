/* The Bots Phase 1 API contract (swarm COMMON.md). The backend
 * lane implements these shapes; this file is the frontend's copy. Every
 * /api/bots route 404s unless the session user has labs_bots=true. */

export type BotState = 'active' | 'paused'

export type RoundState = 'queued' | 'running' | 'grading' | 'graded' | 'blocked' | 'failed'

export type RoundGradeSummary = { passed: boolean; l1_passed: number; l1_total: number }

export type RoundSummary = {
  id: number
  kind: string
  state: RoundState
  model: string
  started_at: string | null
  finished_at: string | null
  cost_usd: number | null
  grade: RoundGradeSummary | null
}

export type Check = { name: string; ok: boolean; detail: string }

export type Round = Omit<RoundSummary, 'grade'> & {
  prompt_hash: string | null
  output_md: string | null
  home_task: number | null
  grade: { passed: boolean; l1: Check[]; l2: Check[] | null } | null
}

export type BotSummary = {
  slug: string
  name: string
  job: string
  state: BotState
  home_task: number | null
  weekly_cap_usd: number
  spend_week_usd: number
  next_round_at: string | null
  last_round: RoundSummary | null
  waiting_on_you: number
  /** What waits, as links (the band pill lists them). Absent on an older
   *  backend; the pill then just opens the Plan tab. */
  waiting_items?: WaitingItem[]
  /** Phase 2. Absent on a Phase 1 backend; read through the helpers below. */
  autonomy?: Autonomy
  live_team?: number
  decided_today?: number
}

export type Autonomy = 'auto' | 'ask'

/** One thing waiting on the owner: the newest plan's sign-off, or a team
 *  thread whose card needs a human tap. */
export type WaitingItem =
  | { kind: 'plan'; round_id: number; title: string }
  | { kind: 'thread'; task: number; title: string }

export type Rhythm = {
  id: number | string
  kind: string
  every: string
  at: string | null
  tz: string | null
  model: string | null
  signoff: boolean
  next_fire_at: string | null
  /** Phase 2. A Phase 1 backend omits it; treat missing as enabled. */
  enabled?: boolean
}

/** The body of POST /rhythms (and the editable part of PATCH). */
export type RhythmInput = {
  kind: string
  every: string
  at: string | null
  tz: string | null
  model: string | null
  signoff: boolean
  enabled?: boolean
}

/** The editable charter fields (PATCH /api/bots/{slug}). */
export type BotPatch = {
  name?: string
  job?: string
  persona?: string
  rules?: string[]
  skills?: string[]
  weekly_cap_usd?: number
  autonomy?: Autonomy
}

export type TeamStatus = 'running' | 'asked_input' | 'waiting_you' | 'done' | 'stalled' | 'idle'

/** One tile of the live team grid (GET team/live, polled every 5s). */
export type TeamLive = {
  task: number
  title: string
  model: string
  status: TeamStatus | string
  last_excerpt: string | null
  last_activity_at: string | null
  cost_usd: number | null
  decisions: number
}

export type BotEventKind = 'spawn' | 'answer' | 'nudge' | 'close' | 'evaluate' | 'notify' | 'pause' | 'round'

/** One automatic decision ("decided for you" feed). */
export type BotEvent = {
  id: number | string
  at: string
  kind: BotEventKind | string
  task: number | null
  summary: string
  why: string | null
}

export type BotByTask = { bot: BotSummary; role: 'home' | 'team' }

export type Memory = {
  id: number | string
  fact: string
  source_round: number | null
  confidence: number
  created_at: string
}

export type Team = {
  task: number
  title: string
  model: string
  status: string
  last_decision: string | null
  why: string | null
  updated_at: string | null
}

export type Arc = {
  id: number | string
  phase: string
  start: string | null
  end: string | null
  state: string
  approved: boolean
}

/** The charter is free-form JSON owned by the evals lane (MARKETING_CHARTER). */
export type Charter = Record<string, unknown>

export type BotDetail = {
  bot: BotSummary
  charter: Charter
  rhythms: Rhythm[]
  memory: Memory[]
  team: Team[]
  arcs: Arc[]
  rounds: RoundSummary[]
  /** Phase 2.1. The newest round with a parsed plan; null = no plan yet.
   *  ABSENT on an older backend: read it as "unknown", not "none". */
  plan?: Plan | null
}

/* ------------------------------------------------------------ Phase 2.1 */

export type PlanStatus =
  | 'awaiting_signoff' | 'approved' | 'changes_requested' | 'proposed' | 'blocked' | 'superseded'

export type PlanPhase = { phase: string; start: string | null; end: string | null; approved: boolean }
export type PlanItem = { date: string | null; title: string; detail: string; thread: string | null }
export type PlanThread = { title: string; model: string; brief: string }

/** GET /api/bots/{slug} -> plan (swarm3 COMMON.md section C). */
export type Plan = {
  round_id: number
  kind: string
  created_at: string | null
  status: PlanStatus | string
  state_of_play: string
  arc: { title: string; summary: string } | null
  phases: PlanPhase[]
  window: { label: string; start: string; end: string } | null
  items: PlanItem[]
  asks: string[]
  threads: PlanThread[]
  held_actions: number
  output_md: string
}

/** The round kinds a person can start by hand. weekly_plan is the default. */
export const ROUND_KINDS: { value: string; label: string }[] = [
  { value: 'weekly_plan', label: 'Weekly plan' },
  { value: 'daily_check', label: 'Daily check' },
  { value: 'monthly_review', label: 'Monthly review' },
]

/* Create bot wizard (POST /api/bots/draft, POST /api/bots). */

export type DraftRhythm = { kind: string; every: string; at: string; model: string; signoff: boolean }

export type BotDraft = {
  name: string
  job: string
  persona: string
  rules: string[]
  weekly_cap_usd: number
  autonomy: Autonomy
  rhythms: DraftRhythm[]
}

export type WizardMessage = { role: 'user' | 'neo'; text: string }

export type WizardTurn = { reply: string; ready: boolean; draft: BotDraft; ai: boolean }
