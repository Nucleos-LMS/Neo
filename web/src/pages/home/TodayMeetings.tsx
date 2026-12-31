import { useCallback, useContext, useEffect, useState } from 'react'
import { neoLinkProps } from '../../components/LinkLongPress'
import clsx from 'clsx'
import { useNavigate } from 'react-router-dom'
import {
  ArrowSquareOut, CaretDown, ChatCircleText, Check, Crown, Sparkle, VideoCamera,
} from '@phosphor-icons/react'
import { getMeetings, respondToMeeting, type Meeting } from '../../lib/api'
import { useRefreshHandler } from '../../lib/refresh'
import { usePaintState } from '../../lib/paintCache'
import { AccentButton } from '../../components/ui'
import { OpenTaskPanelCtx, fmtTime, useStartNeoTask } from './shared'
import { TileAsk, TILE_HEAD_PAD } from './tileChrome'

/* Extracted from HomePage.tsx, which is 3,900 lines. Behaviour is
 * unchanged — this is a move, not a rewrite. The CTA inside it now goes
 * through <AccentButton>, which is the reason this panel was open at all.
 */

/** Prompt for an on-the-spot meeting prep brief when no prep thread exists. */
function prepPrompt(m: Meeting): string {
  return [
    `Prep me for today's meeting "${m.title}"${m.start ? ` at ${fmtTime(m.start)}` : ''}.`,
    ...(m.attendees.length
      ? [`Attendees: ${m.attendees.map(a => `${a.name} <${a.email}>`).join(', ')}`]
      : []),
    ...(m.location ? [`Location: ${m.location}`] : []),
    '',
    'Research the attendees and any prior threads — past meetings, email, CRM, prior Neo tasks — and give me a short skimmable brief: who they are, the state of the relationship, open threads, and 2-4 talking points.',
  ].join('\n')
}

export function TodayMeetings() {
  const navigate = useNavigate()
  const openTaskPanel = useContext(OpenTaskPanelCtx)
  const { start: startNeo, busy: echoBusy } = useStartNeoTask()
  // Keyed by the local day: yesterday's list must never paint as today's.
  const [meetings, setMeetings] = usePaintState<Meeting[] | null>(
    `home:meetings:${new Date().toLocaleDateString('en-CA')}`,
    null,
  )
  const [open, setOpen] = useState<string | null>(null)
  const [nowMs, setNowMs] = useState(() => Date.now())

  const load = useCallback((signal?: AbortSignal) => {
    return getMeetings(signal)
      .then(r => setMeetings(r.meetings ?? []))
      .catch(() => setMeetings(prev => prev ?? []))
  }, [])

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal)
    // Keep the Now/Next highlighting honest while the page sits open.
    const iv = window.setInterval(() => setNowMs(Date.now()), 60_000)
    return () => {
      ctrl.abort()
      window.clearInterval(iv)
    }
  }, [load])

  useRefreshHandler(() => load())

  if (meetings === null) return null
  if (meetings.length === 0) {
    return (
      <section className="h-full rounded-3xl border border-line/70 bg-surface/75 p-2 backdrop-blur-xl shadow-[0_1px_0_rgba(255,255,255,0.04)_inset,0_16px_40px_-20px_rgba(0,0,0,0.55)] sm:p-3">
        <h2 className={`flex items-center gap-1 pl-3 pb-1 pt-2 ${TILE_HEAD_PAD} text-2xs font-medium uppercase tracking-wide text-ink-muted`}>
          Today's meetings
          <TileAsk />
        </h2>
        <p className="px-3 pb-3 pt-1 text-[13px] text-ink-muted">
          Nothing on the calendar today.
        </p>
      </section>
    )
  }

  const isNow = (m: Meeting) =>
    m.start != null && m.end != null && m.start <= nowMs && nowMs < m.end
  const nextUp = meetings.find(m => (m.start ?? 0) > nowMs)

  return (
    <section className="h-full rounded-3xl border border-line/70 bg-surface/75 p-2 backdrop-blur-xl shadow-[0_1px_0_rgba(255,255,255,0.04)_inset,0_16px_40px_-20px_rgba(0,0,0,0.55)] sm:p-3">
      <h2 className={`flex items-center gap-1 pl-3 pb-1 pt-2 ${TILE_HEAD_PAD} text-2xs font-medium uppercase tracking-wide text-ink-muted`}>
        Today's meetings
        <TileAsk />
      </h2>
      <ul className="max-h-[24rem] divide-y divide-line overflow-y-auto overscroll-contain">
        {meetings.map(m => {
          const expanded = open === m.id
          const live = isNow(m)
          const next = !live && nextUp?.id === m.id
          const past = m.end != null && m.end <= nowMs
          const accepted = m.attendees.filter(a => a.response === 'accepted' || a.response === 'organizer').length
          return (
            <li key={m.id}>
              <div className="flex w-full items-center gap-3 rounded-xl p-3 transition-colors hover:bg-bubble/40">
                <button
                  type="button"
                  onClick={() => setOpen(expanded ? null : m.id)}
                  aria-expanded={expanded}
                  className="flex min-w-0 flex-1 items-center gap-3 text-left"
                >
                  <span className={clsx('w-[4.5rem] shrink-0 text-[13px] tabular-nums', past ? 'text-ink-muted' : 'text-ink-soft')}>
                    {m.start != null ? fmtTime(m.start) : '—'}
                  </span>
                  <span className={clsx('min-w-0 flex-1 truncate text-[15px] font-medium', past ? 'text-ink-muted' : 'text-ink')}>
                    {m.title}
                  </span>
                  {live && (
                    <span className="shrink-0 rounded-pill bg-green-soft px-2 py-0.5 text-2xs font-semibold text-green-deep">
                      Now
                    </span>
                  )}
                  {next && (
                    <span className="shrink-0 rounded-pill bg-blue-soft px-2 py-0.5 text-2xs font-medium text-blue-deep">
                      Next
                    </span>
                  )}
                </button>
                {(live || next) && m.join_url && !expanded && (
                  <AccentButton accent="green" size="xs" hover="none" className="shrink-0 gap-1 transition-transform hover:scale-[1.03]" aria-label={`Join ${m.title}`}
                    onClick={() => window.open(m.join_url!, '_blank', 'noopener,noreferrer')}>
                    <VideoCamera size={12} weight="fill" />
                    Join
                  </AccentButton>
                )}
                <CaretDown
                  size={13}
                  weight="bold"
                  aria-hidden
                  className={clsx(
                    'pointer-events-none shrink-0 text-ink-muted transition-transform',
                    expanded && 'rotate-180',
                  )}
                />
              </div>

              {expanded && (
                <div className="space-y-3 px-3 pb-3 pl-[5.25rem]">
                  <p className="text-[13px] text-ink-muted">
                    {m.start != null && m.end != null && `${fmtTime(m.start)} – ${fmtTime(m.end)}`}
                    {m.location ? ` · ${m.location}` : ''}
                  </p>
                  {m.attendees.length > 0 && (
                    <div className="flex flex-wrap gap-1.5">
                      {m.attendees.map(a => (
                        <span
                          key={a.email}
                          title={`${a.email} · ${a.response}`}
                          className={clsx(
                            'inline-flex items-center gap-1 rounded-pill border px-2 py-0.5 text-2xs',
                            a.response === 'accepted' || a.response === 'organizer'
                              ? 'border-green/30 text-ink-soft'
                              : 'border-line text-ink-muted',
                          )}
                        >
                          {(a.response === 'accepted' || a.response === 'organizer') && (
                            <Check size={9} weight="bold" className="text-green" />
                          )}
                          {a.name.split('@')[0]}
                        </span>
                      ))}
                      <span className="self-center text-2xs text-ink-muted">
                        {accepted}/{m.attendees.length} accepted
                      </span>
                    </div>
                  )}
                  {m.notes && (
                    <p className="line-clamp-3 whitespace-pre-wrap text-[13px] leading-relaxed text-ink-soft">
                      {m.notes}
                    </p>
                  )}
                  <div className="flex flex-wrap items-center gap-2">
                    {m.join_url && (
                      <AccentButton accent="green" hover="none" className="px-3 text-[13px] transition-transform hover:scale-[1.02]" href={m.join_url}
                        target="_blank"
                        rel="noopener noreferrer">
                        <VideoCamera size={14} weight="fill" />
                        Join meeting
                      </AccentButton>
                    )}
                    {m.task_number != null ? (
                      <button
                        type="button"
                        onClick={() => {
                          if (openTaskPanel) openTaskPanel({ task: m.task_number!, title: m.title })
                          else navigate(`/tasks/${m.task_number}`)
                        }}
                        {...neoLinkProps(`/tasks/${m.task_number}`, m.title ? `Prep: ${m.title}` : undefined)}
                        className="inline-flex items-center gap-1.5 rounded-pill border border-line px-3 py-1.5 text-[13px] font-medium text-ink transition-colors hover:bg-bubble"
                      >
                        <ChatCircleText size={14} weight="duotone" />
                        Prep thread
                      </button>
                    ) : (
                      <button
                        type="button"
                        disabled={echoBusy != null}
                        onClick={() => startNeo(`prep-${m.id}`, prepPrompt(m), `Prep: ${m.title}`)}
                        className={clsx(
                          'inline-flex items-center gap-1.5 rounded-pill border border-line px-3 py-1.5 text-[13px] font-medium text-ink transition-colors',
                          echoBusy === `prep-${m.id}` ? 'opacity-60' : 'hover:bg-bubble',
                        )}
                      >
                        <Sparkle size={13} weight="fill" className="text-blue" />
                        {echoBusy === `prep-${m.id}` ? 'Starting…' : 'Prep with Neo'}
                      </button>
                    )}
                    {m.event_id && !m.is_organizer && (
                      <MeetingRsvp meeting={m} />
                    )}
                    {/* You host this one — RSVP doesn't apply. Say so, so the
                        absent Accept/Decline reads as "you're the organizer"
                        rather than a broken card. */}
                    {m.is_organizer && (
                      <span className="inline-flex items-center gap-1 rounded-pill bg-bubble px-2.5 py-1.5 text-2xs font-medium text-ink-soft">
                        <Crown size={12} weight="fill" className="text-amber" />
                        You're organizing
                      </span>
                    )}
                    {m.web_link && (
                      <a
                        href={m.web_link}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center gap-1 rounded-pill px-2 py-1.5 text-2xs text-ink-muted transition-colors hover:text-ink"
                      >
                        <ArrowSquareOut size={12} weight="bold" />
                        Outlook
                      </a>
                    )}
                  </div>
                </div>
              )}
            </li>
          )
        })}
      </ul>
    </section>
  )
}

/** RSVP segment on an expanded meeting row: change your
 *  response without leaving Neo. The response goes out via Exchange; state
 *  updates optimistically and the meetings cache is busted server-side. */
export function MeetingRsvp({ meeting }: { meeting: Meeting }) {
  const norm = (r?: string) =>
    r === 'accepted' ? 'accept' : r === 'tentativelyAccepted' ? 'tentative' : r === 'declined' ? 'decline' : null
  const [mine, setMine] = useState<string | null>(norm(meeting.my_response))
  const [busy, setBusy] = useState<string | null>(null)
  const act = async (r: 'accept' | 'tentative' | 'decline') => {
    if (busy || !meeting.event_id) return
    setBusy(r)
    try {
      await respondToMeeting(meeting.event_id, r)
      setMine(r)
    } catch {
      /* leave state as-is; next widget refresh shows truth */
    } finally {
      setBusy(null)
    }
  }
  const opts: Array<['accept' | 'tentative' | 'decline', string, string]> = [
    ['accept', 'Accept', 'text-green'],
    ['tentative', 'Maybe', 'text-amber-600'],
    ['decline', 'Decline', 'text-red'],
  ]
  return (
    <span className="inline-flex overflow-hidden rounded-pill border border-line">
      {opts.map(([r, label, tint]) => (
        <button
          key={r}
          type="button"
          disabled={busy != null}
          onClick={() => act(r)}
          className={clsx(
            'px-2.5 py-1.5 text-2xs font-medium transition-colors',
            'border-l border-line first:border-l-0',
            mine === r ? clsx('bg-bubble', tint) : 'text-ink-muted hover:bg-bubble/50 hover:text-ink',
          )}
        >
          {busy === r ? '…' : label}
        </button>
      ))}
    </span>
  )
}
