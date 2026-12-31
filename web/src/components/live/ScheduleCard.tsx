import { useEffect, useMemo, useState } from 'react'
import {
  CalendarBlank, CaretDown, CaretUp, CheckCircle, CircleNotch, VideoCamera,
} from '@phosphor-icons/react'
import clsx from 'clsx'
import { AccentButton } from '../ui'
import { SELF } from '../../lib/people'
import {
  getAvailability, bookScheduleSlot, type AvailabilityWindow,
} from '../../lib/api'

/**
 * Schedule card (the owner's calendar-card concept A/B, approved).
 *
 * Emitted by the brain as a draft card {type:'schedule', title, attendees,
 * slots:[{start,end,label}], description?}. Starts COLLAPSED: the slot list
 * with per-slot attendee-fit, computed live from ground truth (Graph events +
 * getSchedule busy — never model-rendered). Expanding opens the week strip:
 * day columns, the owner's events as solid blocks, attendee busy as hatched
 * overlay, candidates as dashed green slots. Tapping a slot → confirm →
 * Create invite (the only booking action) → live/booked state.
 */

type Slot = { start: string; end: string; label?: string }
type Booked = { start: string; end: string; event_id?: string; web_link?: string; join_url?: string }

const DAY_START = 8 // 8 AM
const DAY_END = 18 // 6 PM
const PX_PER_HOUR = 34

// Distinct overlay color per calendar so each attendee's busy blocks are
// visually separable, not one undifferentiated gray hatch (
// "each calendar shown should be an additional layover color"). The user's own
// events keep the blue used for their event blocks below; each attendee draws
// from this palette in order, with a matching legend swatch.
const SELF_RGB = '59,130,246' // blue — matches the user's own event blocks
const CAL_PALETTE: string[] = [
  '139,92,246',  // violet
  '249,115,22',  // orange
  '20,184,166',  // teal
  '236,72,153',  // pink
  '234,179,8',   // amber
  '6,182,212',   // cyan
]

function parseLocal(s: string): Date {
  // Server returns wall-clock times already in the card's timezone.
  return new Date(s)
}

function fmtTime(d: Date): string {
  return d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })
}

function fmtSlot(slot: Slot): string {
  if (slot.label) return slot.label
  const s = parseLocal(slot.start)
  const e = parseLocal(slot.end)
  const day = s.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' })
  return `${day} · ${fmtTime(s)} – ${fmtTime(e)}`
}

function overlaps(aS: Date, aE: Date, bS: Date, bE: Date): boolean {
  return aS < bE && bS < aE
}

export function ScheduleCard({
  taskNumber,
  rowId,
  meta,
}: {
  taskNumber: number | string
  rowId: number
  meta: Record<string, unknown> | undefined
}) {
  const m = meta ?? {}
  const title = typeof m.title === 'string' && m.title ? m.title : 'Scheduling'
  const attendees = (Array.isArray(m.attendees) ? m.attendees : [])
    .filter((a): a is string => typeof a === 'string')
    .filter(a => a.toLowerCase() !== SELF.email.toLowerCase())
  const slots: Slot[] = (Array.isArray(m.slots) ? m.slots : []).filter(
    (s): s is Slot => !!s && typeof (s as Slot).start === 'string' && typeof (s as Slot).end === 'string',
  )
  const [booked, setBooked] = useState<Booked | null>((m.booked as Booked) ?? null)
  useEffect(() => {
    if (m.booked) setBooked(m.booked as Booked)
  }, [m.booked])

  const [expanded, setExpanded] = useState(false)
  const [avail, setAvail] = useState<AvailabilityWindow | null>(null)
  const [loading, setLoading] = useState(false)
  const [confirmSlot, setConfirmSlot] = useState<Slot | null>(null)
  const [bookingBusy, setBookingBusy] = useState(false)
  const [error, setError] = useState('')

  // Window = min slot start → max slot end, padded to full days.
  const window_ = useMemo(() => {
    if (!slots.length) return null
    const starts = slots.map(s => parseLocal(s.start).getTime())
    const ends = slots.map(s => parseLocal(s.end).getTime())
    const s = new Date(Math.min(...starts)); s.setHours(0, 0, 0, 0)
    const e = new Date(Math.max(...ends)); e.setHours(23, 59, 59, 0)
    return { start: s, end: e }
  }, [slots])

  // Availability loads on first expand (and refreshes when re-opened).
  useEffect(() => {
    if (!expanded || !window_) return
    const ctrl = new AbortController()
    setLoading(true)
    const iso = (d: Date) =>
      `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}T${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:00`
    getAvailability(taskNumber, iso(window_.start), iso(window_.end), attendees, ctrl.signal)
      .then(a => setAvail(a))
      .catch(() => setError('Could not load calendars.'))
      .finally(() => setLoading(false))
    return () => ctrl.abort()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expanded, taskNumber])

  // Per-slot attendee fit, from ground truth once loaded.
  const slotFit = (slot: Slot): 'unknown' | 'free' | 'conflict' => {
    if (!avail) return 'unknown'
    const s = parseLocal(slot.start)
    const e = parseLocal(slot.end)
    for (const blocks of Object.values(avail.busy)) {
      for (const b of blocks) {
        if (overlaps(s, e, parseLocal(b.start), parseLocal(b.end))) return 'conflict'
      }
    }
    for (const ev of avail.events) {
      if (!ev.all_day && overlaps(s, e, parseLocal(ev.start), parseLocal(ev.end))) return 'conflict'
    }
    return 'free'
  }

  const book = async (slot: Slot) => {
    setBookingBusy(true)
    setError('')
    try {
      const r = await bookScheduleSlot(taskNumber, rowId, { start: slot.start, end: slot.end })
      if (r.ok && r.meta && (r.meta as { booked?: Booked }).booked) {
        setBooked((r.meta as { booked?: Booked }).booked!)
        setConfirmSlot(null)
      } else {
        setError('Booking failed — try again.')
      }
    } catch {
      setError('Booking failed — try again.')
    } finally {
      setBookingBusy(false)
    }
  }

  // Days covered by the window, for the expanded strip.
  const days = useMemo(() => {
    if (!window_) return []
    const out: Date[] = []
    const d = new Date(window_.start)
    while (d <= window_.end && out.length < 7) {
      out.push(new Date(d))
      d.setDate(d.getDate() + 1)
    }
    return out
  }, [window_])

  // Stable color per attendee calendar, keyed by email (order = card order).
  const calColor = useMemo(() => {
    const map = new Map<string, string>()
    attendees.forEach((email, i) => {
      map.set(email.toLowerCase(), CAL_PALETTE[i % CAL_PALETTE.length])
    })
    return map
  }, [attendees])
  const busyRgb = (who: string) => calColor.get(who.toLowerCase()) ?? '127,127,127'

  const blockPos = (startS: string, endS: string) => {
    const s = parseLocal(startS)
    const e = parseLocal(endS)
    const top = Math.max(0, (s.getHours() + s.getMinutes() / 60 - DAY_START) * PX_PER_HOUR)
    const height = Math.max(14, ((e.getTime() - s.getTime()) / 3600000) * PX_PER_HOUR)
    return { top, height: Math.min(height, (DAY_END - DAY_START) * PX_PER_HOUR - top) }
  }
  const sameDay = (a: Date, b: Date) =>
    a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate()

  // ---- BOOKED (live) state ----
  if (booked) {
    const s = parseLocal(booked.start)
    return (
      <div className="px-4 sm:px-8">
        <article className="ml-12 max-w-[34rem] overflow-hidden rounded-card border border-green/40 bg-paper shadow-soft">
          <div className="flex items-center gap-2 border-b border-line px-4 py-2.5">
            <CalendarBlank size={16} weight="fill" className="text-green" />
            <span className="text-2xs font-medium uppercase tracking-wide text-ink-soft">Scheduled</span>
            <span className="ml-auto inline-flex items-center gap-1 rounded-pill bg-green-soft px-2.5 py-0.5 text-2xs font-medium uppercase text-green-deep">
              <CheckCircle size={12} weight="fill" /> Booked
            </span>
          </div>
          <div className="px-4 py-3">
            <p className="text-[14px] font-medium text-ink">{title}</p>
            <p className="mt-0.5 text-xs text-ink-soft">
              {s.toLocaleDateString(undefined, { weekday: 'long', month: 'short', day: 'numeric' })}
              {' · '}{fmtTime(s)} – {fmtTime(parseLocal(booked.end))}
              {attendees.length > 0 && <> · with {attendees.map(a => a.split('@')[0]).join(', ')}</>}
            </p>
            <div className="mt-2 flex gap-2">
              {booked.join_url && (
                <AccentButton weight="medium" uppercase href={booked.join_url} target="_blank" rel="noopener noreferrer">
                  <VideoCamera size={14} weight="fill" /> Join
                </AccentButton>
              )}
              {booked.web_link && (
                <a href={booked.web_link} target="_blank" rel="noopener noreferrer"
                   className="inline-flex items-center gap-1.5 rounded-pill bg-bubble px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink-soft hover:text-ink">
                  Open in calendar
                </a>
              )}
            </div>
          </div>
        </article>
      </div>
    )
  }

  // ---- PROPOSAL (collapsed / expanded) ----
  return (
    <div className="px-4 sm:px-8">
      <article className="ml-12 max-w-[40rem] overflow-hidden rounded-card border border-line bg-paper shadow-soft">
        <div className="flex items-center gap-2 border-b border-line px-4 py-2.5">
          <CalendarBlank size={16} weight="fill" className="text-blue" />
          <span className="text-2xs font-medium uppercase tracking-wide text-ink-soft">
            Scheduling · {title}
          </span>
          <span className="ml-auto rounded-pill bg-blue-soft px-2.5 py-0.5 text-2xs font-medium uppercase text-blue-deep">
            {slots.length} option{slots.length === 1 ? '' : 's'}
          </span>
        </div>

        {/* Collapsed: slot list with live fit. Tap = confirm panel. */}
        <div className="px-4 py-3">
          {slots.map((slot, i) => {
            const fit = slotFit(slot)
            const isConfirm = confirmSlot === slot
            return (
              <div key={i}>
                <button
                  type="button"
                  onClick={() => setConfirmSlot(isConfirm ? null : slot)}
                  className={clsx(
                    'mb-1.5 flex w-full items-center gap-2 rounded-card border px-3 py-2 text-left text-[13px] transition-colors',
                    isConfirm
                      ? 'border-green bg-green/5 text-ink'
                      : 'border-line text-ink hover:bg-bubble/50',
                  )}
                >
                  <span className="font-medium">{fmtSlot(slot)}</span>
                  <span className={clsx(
                    'ml-auto text-2xs',
                    fit === 'free' ? 'text-green' : fit === 'conflict' ? 'text-amber-600' : 'text-ink-muted',
                  )}>
                    {fit === 'free' ? 'everyone free' : fit === 'conflict' ? 'conflict' : ''}
                  </span>
                </button>
                {isConfirm && (
                  <div className="mb-2 rounded-card border border-green/40 bg-green/[0.04] px-3 py-2.5">
                    <p className="text-xs text-ink-soft">
                      {title} — you{attendees.length > 0 && <> + {attendees.map(a => a.split('@')[0]).join(', ')}</>} · Teams link auto-added. Invites send when you tap.
                    </p>
                    <div className="mt-2 flex gap-2">
                      <button
                        type="button"
                        disabled={bookingBusy}
                        onClick={() => book(slot)}
                        className={clsx(
                          'inline-flex items-center gap-1.5 rounded-pill bg-blue px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-on-blue',
                          bookingBusy ? 'cursor-wait opacity-60' : 'hover:brightness-110',
                        )}
                      >
                        {bookingBusy ? <CircleNotch size={14} className="animate-spin" /> : <CheckCircle size={14} weight="fill" />}
                        {bookingBusy ? 'Booking…' : 'Create invite'}
                      </button>
                      <button type="button" onClick={() => setConfirmSlot(null)}
                              className="rounded-pill bg-bubble px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink-soft hover:text-ink">
                        Back
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )
          })}
          {error && <p className="mt-1 text-2xs text-red">{error}</p>}
        </div>

        {/* Expand: the week strip with live calendars. */}
        <button
          type="button"
          onClick={() => setExpanded(e => !e)}
          className="flex w-full items-center gap-2 border-t border-line px-4 py-2 text-left text-2xs font-medium text-blue transition-colors hover:bg-bubble/40"
        >
          {expanded ? <CaretUp size={12} weight="bold" /> : <CaretDown size={12} weight="bold" />}
          {expanded ? 'Hide calendars' : 'Show calendars'}
          <span className="ml-auto text-ink-muted">
            you{attendees.length > 0 && ` + ${attendees.map(a => a.split('@')[0]).join(', ')}`}
          </span>
        </button>

        {expanded && (
          <div className="border-t border-line bg-canvas/30 px-3 pb-3 pt-2">
            {loading && (
              <p className="flex items-center gap-2 px-1 py-3 text-2xs text-ink-muted">
                <CircleNotch size={14} className="animate-spin" /> Reading calendars…
              </p>
            )}
            {avail && (
              <>
              {/* Legend — one swatch per calendar so the overlay colors read. */}
              <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1 px-1">
                <span className="inline-flex items-center gap-1.5 text-2xs text-ink-soft">
                  <span className="h-2.5 w-2.5 rounded-[3px] border"
                        style={{ borderColor: `rgba(${SELF_RGB},.5)`, backgroundColor: `rgba(${SELF_RGB},.2)` }} />
                  You
                </span>
                {attendees.map((email, i) => {
                  const rgb = CAL_PALETTE[i % CAL_PALETTE.length]
                  return (
                    <span key={email} className="inline-flex items-center gap-1.5 text-2xs text-ink-soft">
                      <span className="h-2.5 w-2.5 rounded-[3px]"
                            style={{
                              border: `1px solid rgba(${rgb},.5)`,
                              backgroundImage: `repeating-linear-gradient(45deg, rgba(${rgb},.4) 0 3px, transparent 3px 6px)`,
                            }} />
                      {email.split('@')[0]}
                    </span>
                  )
                })}
              </div>
              <div className="overflow-x-auto">
                <div className="grid min-w-[520px]" style={{ gridTemplateColumns: `34px repeat(${days.length}, 1fr)` }}>
                  <div />
                  {days.map(d => (
                    <div key={d.toISOString()} className="pb-1 text-center text-2xs font-medium text-ink-soft">
                      {d.toLocaleDateString(undefined, { weekday: 'short' })}{' '}
                      <span className="text-ink">{d.getDate()}</span>
                    </div>
                  ))}
                  <div className="relative" style={{ height: (DAY_END - DAY_START) * PX_PER_HOUR }}>
                    {Array.from({ length: DAY_END - DAY_START }, (_, i) => (
                      <span key={i} className="absolute right-1 -translate-y-1.5 text-[9px] text-ink-muted"
                            style={{ top: i * PX_PER_HOUR }}>
                        {((DAY_START + i + 11) % 12) + 1}{DAY_START + i < 12 ? 'a' : 'p'}
                      </span>
                    ))}
                  </div>
                  {days.map(day => (
                    <div key={day.toISOString()}
                         className="relative border-l border-line"
                         style={{
                           height: (DAY_END - DAY_START) * PX_PER_HOUR,
                           backgroundImage: `repeating-linear-gradient(to bottom, transparent 0 ${PX_PER_HOUR - 1}px, var(--tw-color-line, rgba(127,127,127,.15)) ${PX_PER_HOUR - 1}px ${PX_PER_HOUR}px)`,
                         }}>
                      {avail.events
                        .filter(ev => !ev.all_day && sameDay(parseLocal(ev.start), day))
                        .map((ev, i) => {
                          const p = blockPos(ev.start, ev.end)
                          return (
                            <div key={`e${i}`} title={`${ev.subject} · ${ev.local_label}`}
                                 className="absolute left-0.5 right-0.5 overflow-hidden rounded-[5px] border border-blue/25 bg-blue/15 px-1 text-[9px] leading-tight text-ink"
                                 style={{ top: p.top, height: p.height }}>
                              {ev.subject}
                            </div>
                          )
                        })}
                      {Object.entries(avail.busy).flatMap(([who, blocks]) => {
                        const rgb = busyRgb(who)
                        return blocks
                          .filter(b => sameDay(parseLocal(b.start), day))
                          .map((b, i) => {
                            const p = blockPos(b.start, b.end)
                            return (
                              <div key={`b${who}${i}`} title={`${who.split('@')[0]} busy`}
                                   className="absolute left-0.5 right-0.5 rounded-[5px] border border-dashed"
                                   style={{
                                     top: p.top, height: p.height,
                                     borderColor: `rgba(${rgb},.55)`,
                                     backgroundImage: `repeating-linear-gradient(45deg, rgba(${rgb},.22) 0 4px, transparent 4px 8px)`,
                                   }} />
                            )
                          })
                      })}
                      {slots
                        .filter(s => sameDay(parseLocal(s.start), day))
                        .map((s, i) => {
                          const p = blockPos(s.start, s.end)
                          const fit = slotFit(s)
                          return (
                            <button key={`s${i}`} type="button" onClick={() => setConfirmSlot(s)}
                                    className={clsx(
                                      'absolute left-0.5 right-0.5 rounded-[5px] border-[1.5px] border-dashed text-[9px] font-semibold',
                                      fit === 'conflict'
                                        ? 'border-amber-500 bg-amber-500/10 text-amber-600'
                                        : 'border-green bg-green/10 text-green',
                                    )}
                                    style={{ top: p.top, height: p.height }}>
                              ◇ {fmtTime(parseLocal(s.start))}
                            </button>
                          )
                        })}
                    </div>
                  ))}
                </div>
              </div>
              </>
            )}
          </div>
        )}
      </article>
    </div>
  )
}
