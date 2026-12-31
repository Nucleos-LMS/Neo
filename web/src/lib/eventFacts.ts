import { mailPeople, type MailPerson } from './mailAddress'

/**
 * What an invitation is really sent with, read exactly as the server reads it
 * (`event_facts` in neo/core/card_view.py). Both are tested with
 * neo/web/tests/event_card_cases.json: change them together.
 */
export type EventFacts = {
  title: string
  attendees: MailPerson[]
  minutes: number
  text: string
  location: string
  video: 'teams' | 'meet' | 'none'
  /** Why it cannot be sent as it stands; '' when it can. */
  problem: string
}

export function eventFacts(meta: Record<string, unknown> | undefined): EventFacts {
  const m = meta ?? {}
  const words = (k: string) => (typeof m[k] === 'string' ? (m[k] as string).trim() : '')
  const own = mailPeople(m.attendees)
  const attendees = own.length ? own : mailPeople(m.to)
  const title = words('title') || words('subject')
  const unclear = attendees.filter(p => !p.address)
  let problem = ''
  if (!title) problem = 'it has no title'
  else if (!attendees.length) problem = 'it has no attendees'
  else if (unclear.length) {
    problem = `it is not clear which address this is: ${unclear.map(p => p.raw).join(', ')}`
  }
  let text = ''
  for (const k of ['body', 'notes', 'description']) {
    if (m[k] && typeof m[k] !== 'string') problem = problem || 'its text cannot be read'
    else if (words(k)) {
      text = words(k)
      break
    }
  }
  const raw = String(m.duration_min ?? '').trim()
  let video = words('video_provider').toLowerCase()
  if (!video) {
    const asked = ['is_online_meeting', 'online', 'teams_link'].filter(k => k in m)
    video = !asked.length || asked.some(k => Boolean(m[k])) ? 'teams' : 'none'
  }
  return {
    title,
    attendees,
    minutes: (/^[0-9]{1,4}$/.test(raw) ? Number(raw) : 0) || 60,
    text,
    location: words('location'),
    video: video === 'teams' || video === 'meet' ? video : 'none',
    problem,
  }
}

/** 60 → "1 hour", 90 → "1 hour 30 minutes". */
export function lengthInWords(minutes: number): string {
  const h = Math.floor(minutes / 60)
  const rest = minutes % 60
  const say = (n: number, unit: string) => (n ? `${n} ${unit}${n === 1 ? '' : 's'}` : '')
  return [say(h, 'hour'), say(rest, 'minute')].filter(Boolean).join(' ')
}
