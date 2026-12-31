/**
 * Cross-thread alerts in hands-free: while you are talking
 * to Neo in one thread, a reply or a card that lands in ANOTHER of your
 * threads is announced briefly — "New in an earlier task, iOS app: the build
 * passed. Say go to task 3741."
 *
 * The source is the notification bell's own feed (GET /api/notifications):
 * it is already per-user, already only for threads you own (notify_reply /
 * notify_approval go to the task owner alone), and already respects the
 * per-event toggles in Settings. Nothing new is learned about other threads.
 *
 * Alerts are NOT spoken from here. They become ordinary readable items at
 * the END of the hands-free queue, so the provider's floor rules decide when
 * they are heard: never while you hold the floor, always after the item being
 * read. Pure functions only.
 */
import type { NotificationRow } from './api'
import type { Speakable } from './speakable'

/** Alert ids start with `voice-say-` so reading one never moves card focus. */
export const ALERT_ID_PREFIX = 'voice-say-alert-'

/** Default ON; only an explicit false turns it off. */
export function alertsEnabled(setting: boolean | null | undefined): boolean {
  return setting !== false
}

/** The first sentence of a body, plain text, capped for speech. */
export function firstSentence(raw: string, max = 140): string {
  const plain = (raw || '')
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/[*_`#>]+/g, '')
    .replace(/https?:\/\/\S+/g, '')
    .replace(/\s+/g, ' ')
    .trim()
  if (!plain) return ''
  const m = plain.match(/^(.+?[.!?])(?:\s|$)/)
  let s = (m ? m[1] : plain).trim()
  if (s.length > max) s = `${s.slice(0, max).replace(/\s+\S*$/, '')}…`
  return s
}

function shortTitle(raw: string): string {
  const t = (raw || '').replace(/^needs your review:\s*/i, '').replace(/\s+/g, ' ').trim()
  return t.length > 60 ? t.slice(0, 57).replace(/\s+\S*$/, '') : t
}

/** What Neo says for one thread's news. */
export function alertSpeech(row: Pick<NotificationRow, 'kind' | 'title' | 'body' | 'task_number'>): string {
  const n = row.task_number
  const title = shortTitle(row.title)
  const where = title ? `task ${n}, ${title}` : `task ${n}`
  const what = row.kind === 'approval' ? 'a card is waiting for you.'
    : row.kind === 'blocked' ? `it is blocked on you. ${firstSentence(row.body)}`.trim()
      : firstSentence(row.body)
  return `New in ${where}${what ? `: ${what}` : '.'} Say go to task ${n}.`
}

export type AlertScan = {
  alerts: Speakable[]
  /** The newest row id seen — pass back as `sinceId` next time. */
  maxId: number
}

/**
 * New replies/cards in OTHER threads since `sinceId`, one alert per thread
 * (several replies in one thread are one piece of news). `sinceId` null is
 * the first look: it only sets the baseline — what was already there when
 * hands-free started is not news.
 */
export function newAlerts(
  rows: NotificationRow[],
  opts: { sinceId: number | null; current: number },
): AlertScan {
  const maxId = rows.reduce((m, r) => Math.max(m, r.id), opts.sinceId ?? 0)
  if (opts.sinceId == null) return { alerts: [], maxId }
  const since = opts.sinceId
  const byTask = new Map<number, NotificationRow>()
  for (const r of rows) {
    if (r.id <= since) continue
    // 'reply' rows are no longer written but old ones may linger.
    if (r.kind !== 'reply' && r.kind !== 'approval' && r.kind !== 'blocked') continue
    if (r.resolved_at) continue
    if (r.task_number == null || r.task_number === opts.current) continue
    if (r.read_at) continue
    const prev = byTask.get(r.task_number)
    // A card outranks a reply (it is waiting on you); otherwise newest wins.
    if (!prev || (r.kind !== 'reply' && prev.kind === 'reply')
      || (r.kind === prev.kind && r.id > prev.id)) {
      byTask.set(r.task_number, r)
    }
  }
  const alerts = [...byTask.values()]
    .sort((a, b) => a.id - b.id)
    .map(r => ({ id: `${ALERT_ID_PREFIX}${r.task_number}-${r.id}`, text: alertSpeech(r) }))
  return { alerts, maxId }
}

/* The preference, mirrored into localStorage (like lib/money's spend badge)
 * so a session that starts before /api/settings answers still knows it. The
 * server value (user setting `handsfree_thread_alerts`) wins on every load. */
const ALERTS_KEY = 'echo.hfThreadAlerts.v1'

export function threadAlertsSetting(): boolean {
  try {
    return alertsEnabled(localStorage.getItem(ALERTS_KEY) === '0' ? false : null)
  } catch {
    return true
  }
}

export function cacheThreadAlertsSetting(v: boolean | null | undefined): void {
  try {
    localStorage.setItem(ALERTS_KEY, alertsEnabled(v) ? '1' : '0')
  } catch { /* private mode: the default (on) applies */ }
}

/** Poll for other threads' news only while hands-free runs AND it's wanted. */
export function shouldPollAlerts(s: { active: boolean; setting: boolean }): boolean {
  return s.active && s.setting
}
