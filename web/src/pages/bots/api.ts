import type {
  BotByTask, BotDraft, WizardMessage, WizardTurn, BotDetail, BotEvent, BotPatch, BotSummary, Charter, Memory, Plan, Rhythm, RhythmInput,
  Round, RoundSummary, TeamLive,
} from './types'

/* A small JSON client for the Bots routes. It lives here rather than in
 * lib/api.ts so the Labs feature stays inside its own folder and can be
 * removed in one move. Same conventions as lib/api: same-origin /api,
 * credentials included, and the server's `detail` as the human message. */

export class BotsApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.name = 'BotsApiError'
    this.status = status
  }
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response
  try {
    res = await fetch(`/api${path}`, {
      credentials: 'include',
      headers: {
        Accept: 'application/json',
        ...(init?.body ? { 'Content-Type': 'application/json' } : {}),
      },
      ...init,
    })
  } catch (err) {
    if ((err as { name?: string } | null)?.name === 'AbortError') throw err
    throw new BotsApiError(0, 'Neo is updating or briefly unreachable. Please retry in a minute or two.')
  }
  if (!res.ok) {
    let detail = ''
    try {
      const body = (await res.json()) as { detail?: unknown; error?: unknown }
      if (typeof body?.detail === 'string') detail = body.detail.trim()
      // Phase 2 validation errors are 422 {"error": "<a human sentence>"}.
      // Other routes use `error` for a machine code ("not_found"), which is
      // never shown; a sentence has a space in it.
      else if (typeof body?.error === 'string' && (res.status === 422 || /\s/.test(body.error.trim()))) {
        detail = body.error.trim()
      }
    } catch { /* non-JSON error body */ }
    const msg =
      detail ||
      (res.status === 404
        ? "Neo couldn't find that bot."
        : res.status >= 502 && res.status <= 504
          ? 'Neo is updating or briefly unreachable. Please retry in a minute or two.'
          : `Something went wrong (${res.status}). Please try again.`)
    throw new BotsApiError(res.status, msg)
  }
  return (await res.json()) as T
}

export function getLabs(signal?: AbortSignal): Promise<{ labs_bots?: unknown }> {
  return call('/labs', { signal })
}

export function listBots(signal?: AbortSignal): Promise<{ bots: BotSummary[] }> {
  return call('/bots', { signal })
}

export function getBot(slug: string, signal?: AbortSignal): Promise<BotDetail> {
  return call(`/bots/${encodeURIComponent(slug)}`, { signal })
}

export function runRound(slug: string, kind: string): Promise<{ round: RoundSummary }> {
  return call(`/bots/${encodeURIComponent(slug)}/rounds`, {
    method: 'POST',
    body: JSON.stringify({ kind }),
  })
}

export function getRound(slug: string, id: number, signal?: AbortSignal): Promise<{ round: Round }> {
  return call(`/bots/${encodeURIComponent(slug)}/rounds/${id}`, { signal })
}

export function setBotPaused(slug: string, paused: boolean): Promise<{ bot: BotSummary }> {
  return call(`/bots/${encodeURIComponent(slug)}/${paused ? 'pause' : 'resume'}`, { method: 'POST' })
}

const B = (slug: string) => `/bots/${encodeURIComponent(slug)}`

/* Phase 2: editing, live team, decisions, bot-thread lookup. */

export function patchBot(slug: string, patch: BotPatch): Promise<{ bot: BotSummary; charter: Charter }> {
  return call(B(slug), { method: 'PATCH', body: JSON.stringify(patch) })
}

export function addRhythm(slug: string, input: RhythmInput): Promise<{ rhythm: Rhythm }> {
  return call(`${B(slug)}/rhythms`, { method: 'POST', body: JSON.stringify(input) })
}

export function patchRhythm(slug: string, id: Rhythm['id'], patch: Partial<RhythmInput>): Promise<{ rhythm: Rhythm }> {
  return call(`${B(slug)}/rhythms/${encodeURIComponent(String(id))}`, { method: 'PATCH', body: JSON.stringify(patch) })
}

export function deleteRhythm(slug: string, id: Rhythm['id']): Promise<{ ok: boolean }> {
  return call(`${B(slug)}/rhythms/${encodeURIComponent(String(id))}`, { method: 'DELETE' })
}

export function patchMemory(slug: string, id: Memory['id'], fact: string): Promise<{ memory?: Memory; ok?: boolean }> {
  return call(`${B(slug)}/memory/${encodeURIComponent(String(id))}`, { method: 'PATCH', body: JSON.stringify({ fact }) })
}

export function deleteMemory(slug: string, id: Memory['id']): Promise<{ ok: boolean }> {
  return call(`${B(slug)}/memory/${encodeURIComponent(String(id))}`, { method: 'DELETE' })
}

export function getTeamLive(slug: string, signal?: AbortSignal): Promise<{ team: TeamLive[] }> {
  return call(`${B(slug)}/team/live`, { signal })
}

export function getEvents(slug: string, limit = 50, signal?: AbortSignal): Promise<{ events: BotEvent[] }> {
  return call(`${B(slug)}/events?limit=${limit}`, { signal })
}

/** null = this task is not a bot's thread (the server answers 200 null). */
export function getBotByTask(task: number | string, signal?: AbortSignal): Promise<BotByTask | null> {
  return call(`/bots/by-task/${encodeURIComponent(String(task))}`, { signal })
}

/** A bot worker's live status, the same vocabulary as TeamStatus. */
export type BotWorkerRef = { task: number; status: string }
export type BotTaskRef = {
  slug: string; name: string; role: 'home' | 'team'
  /** active | paused (task-list details; absent on older servers). */
  state?: string
  /** home rows: one entry per team thread. */
  workers?: BotWorkerRef[]
  /** home rows: the newest round. */
  last_run?: { kind: string; state: string; at: string | null } | null
  /** team rows: this worker's status. */
  status?: string
}

/** Every thread of the caller's bots, keyed by task number (the task list's badges). */
export function getBotTaskIndex(signal?: AbortSignal): Promise<{ tasks: Record<string, BotTaskRef> }> {
  return call('/bots/task-index', { signal })
}

/* Phase 2.1: sign-off on a plan-bearing round. */

export function approvePlan(slug: string, roundId: number, note?: string): Promise<{ plan: Plan; results: unknown[] }> {
  return call(`${B(slug)}/rounds/${roundId}/approve`, {
    method: 'POST',
    body: JSON.stringify(note ? { note } : {}),
  })
}

export function requestPlanChanges(slug: string, roundId: number, note: string): Promise<{ round_id: number }> {
  return call(`${B(slug)}/rounds/${roundId}/changes`, { method: 'POST', body: JSON.stringify({ note }) })
}

/* Create bot: one chat-wizard turn (drafts only), then the real create. */

export function draftBot(messages: WizardMessage[], draft: BotDraft | null, signal?: AbortSignal): Promise<WizardTurn> {
  return call('/bots/draft', { method: 'POST', body: JSON.stringify({ messages, draft }), signal })
}

export function createBot(draft: BotDraft): Promise<{ bot: BotSummary }> {
  return call('/bots', { method: 'POST', body: JSON.stringify(draft) })
}
