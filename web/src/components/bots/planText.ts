/* Text helpers for the plan UI and bot-thread chat: hiding the machine
 * blocks (```bot-actions / ```bot-plan) a round ends with, recognising the
 * round prompt Neo posts into a bot's home thread, and dated labels. */

/** A fenced bot-* block: ```bot-actions ... ``` (also ~~~, and an
 *  unterminated block running to the end of the text). */
const FENCE = /(^|\n)[ \t]*(`{3,}|~{3,})[ \t]*(bot-[a-z0-9_-]+)[^\n]*\n([\s\S]*?)(?:\n[ \t]*\2[ \t]*(?=\n|$)|$)/gi

export type BotFence = { lang: string; body: string }

export function botFences(md: string): BotFence[] {
  const out: BotFence[] = []
  for (const m of md.matchAll(FENCE)) out.push({ lang: m[3].toLowerCase(), body: m[4] })
  return out
}

/** "3 actions", "1 action", "Plan attached", or a generic label. */
export function fenceLabel(f: BotFence): string {
  if (f.lang === 'bot-actions') {
    try {
      const v = JSON.parse(f.body)
      if (Array.isArray(v)) return v.length === 1 ? '1 action' : `${v.length} actions`
    } catch { /* malformed: fall through */ }
    return 'Actions attached'
  }
  if (f.lang === 'bot-plan') return 'Plan attached'
  return 'Data attached'
}

/** The text with every bot-* fence removed (or replaced by `replace(f)`). */
export function replaceBotFences(md: string, replace: (f: BotFence) => string = () => ''): string {
  return md
    .replace(FENCE, (_all, lead: string, _tick: string, lang: string, body: string) => {
      const r = replace({ lang: lang.toLowerCase(), body })
      return r ? `${lead}${r}` : lead
    })
    .replace(/\n{3,}/g, '\n\n')
    .trim()
}

export function stripBotFences(md: string | null | undefined): string {
  return replaceBotFences(md ?? '')
}

/* ------------------------------------------------------------ round prompt */

const PROMPT_HEAD = /^\s*You are (.+?), a standing Neo bot\b/

/** Is this body the round prompt (backend compose_round_prompt /
 *  compose_decision_prompt)? Optionally pinned to the bot's name. */
export function isRoundPrompt(body: string | null | undefined, botName?: string): boolean {
  const m = PROMPT_HEAD.exec(body ?? '')
  if (!m) return false
  return !botName || m[1].trim().toLowerCase() === botName.trim().toLowerCase()
}

/** "weekly plan", "decision", or "round" when the prompt names no kind. */
export function promptKind(body: string): string {
  const m = /THIS ROUND:\s*([a-z0-9_]+)/i.exec(body)
  if (m) return m[1].replace(/_/g, ' ').toLowerCase()
  if (/DECISION ROUND/.test(body)) return 'decision'
  return 'round'
}

/* ------------------------------------------------------------------ dates */

const DATE_ONLY = /^(\d{4})-(\d{2})-(\d{2})$/

/** "Thu Nov 26" from an ISO date. A bare calendar date is that day
 *  wherever you are; a timestamp is placed in the bot's timezone. */
export function dayLabel(iso: string | null | undefined, tz?: string): string {
  if (!iso) return ''
  const d = DATE_ONLY.exec(iso)
  let when: Date
  let zone: string | undefined
  if (d) {
    when = new Date(Date.UTC(Number(d[1]), Number(d[2]) - 1, Number(d[3]), 12))
    zone = 'UTC'
  } else {
    when = new Date(iso)
    zone = tz || undefined
  }
  if (Number.isNaN(when.getTime())) return ''
  let parts: Intl.DateTimeFormatPart[]
  try {
    parts = new Intl.DateTimeFormat('en-US', { weekday: 'short', month: 'short', day: 'numeric', timeZone: zone }).formatToParts(when)
  } catch {
    // An unknown timezone name: fall back to the viewer's.
    parts = new Intl.DateTimeFormat('en-US', { weekday: 'short', month: 'short', day: 'numeric' }).formatToParts(when)
  }
  const get = (t: string) => parts.find(p => p.type === t)?.value ?? ''
  return `${get('weekday')} ${get('month')} ${get('day')}`
}

/** "Mon Nov 23 to Fri Nov 27" (no dashes in UI copy). */
export function rangeLabel(start: string | null | undefined, end: string | null | undefined, tz?: string): string {
  const a = dayLabel(start, tz)
  const b = dayLabel(end, tz)
  if (a && b && a !== b) return `${a} to ${b}`
  return a || b
}

/** Sort key for a date string; undated sorts last. */
export function dateKey(iso: string | null | undefined): number {
  if (!iso) return Number.POSITIVE_INFINITY
  const d = DATE_ONLY.exec(iso)
  const v = d ? Date.UTC(Number(d[1]), Number(d[2]) - 1, Number(d[3])) : Date.parse(iso)
  return Number.isFinite(v) ? v : Number.POSITIVE_INFINITY
}

/* -------------------------------------------------------- bot-thread chat */

export const PROMPT_ANCHOR = '#bot-round-prompt-'
const BOT_FENCE_HINT = /(`{3,}|~{3,})[ \t]*bot-/i

export type BodyMsg = { id: number | string; body?: string | null; kind?: string }

/** The chat's view of a bot thread's messages: the round prompt collapses
 *  to a one-line chip (unless expanded), and bot-actions / bot-plan fences
 *  in replies become a small inline chip instead of raw JSON. Messages that
 *  need no change keep their identity; no bot = the same array back. */
export function rewriteBotMessages<T extends BodyMsg>(
  info: { bot: { name: string } } | null, messages: T[], expanded: ReadonlySet<string> = new Set(),
): T[] {
  if (!info) return messages
  let changed = false
  const out = messages.map(m => {
    const body = m.body
    if (!body || (m.kind && m.kind !== 'message' && m.kind !== 'progress')) return m
    const id = String(m.id)
    if (isRoundPrompt(body, info.bot.name) || isRoundPrompt(body)) {
      changed = true
      const link = `${PROMPT_ANCHOR}${encodeURIComponent(id)}`
      return {
        ...m,
        body: expanded.has(id)
          ? `[Hide round prompt](${link})\n\n${body}`
          : `[Round prompt (${promptKind(body)}), tap to view](${link})`,
      }
    }
    if (BOT_FENCE_HINT.test(body)) {
      changed = true
      // Adjacent chips share one line: "`3 actions` `Plan attached`".
      const chipped = replaceBotFences(body, f => `\`${fenceLabel(f)}\``)
        .replace(/(`[^`\n]+`)\s*\n\s*\n(?=`[^`\n]+`\s*(?:\n|$))/g, '$1 ')
      return { ...m, body: chipped }
    }
    return m
  })
  return changed ? out : messages
}

/** The prompt chip's look: the link the rewrite emits, styled as a pill. */
export const PROMPT_CHIP_CSS = `a[href^="${PROMPT_ANCHOR}"]{display:inline-flex;align-items:center;gap:.35rem;padding:.2rem .7rem;border-radius:999px;font-size:12px;font-weight:600;text-decoration:none;color:var(--color-purple-deep);background:color-mix(in srgb,var(--color-purple) 14%,transparent);box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--color-purple) 35%,transparent)}a[href^="${PROMPT_ANCHOR}"]::before{content:"⚙";font-size:11px}`
