import { useEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import { Clock, X, CircleNotch, PencilSimple } from '@phosphor-icons/react'
import { ApiError, scheduleDraft, cancelScheduledDraft, type DraftSendSnapshot } from '../../lib/api'
import { AccentButton } from '../ui'

/** Default the picker to tomorrow 9:00 AM local (the common "send in the morning"
 *  case), formatted for <input type="datetime-local">. */
function tomorrow9(): string {
  const d = new Date()
  d.setDate(d.getDate() + 1)
  d.setHours(9, 0, 0, 0)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`
}

/** An epoch (secs) → the "YYYY-MM-DDTHH:mm" wall-clock string an
 *  <input type="datetime-local"> wants, in the browser's local zone. */
function epochToLocalInput(epoch: number): string {
  const d = new Date(epoch * 1000)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`
}

function fmt(epoch: number): string {
  return new Date(epoch * 1000).toLocaleString([], {
    weekday: 'short',
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  })
}

const LOCAL_TZ = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'

/** Timezone choices — the user's local zone first, then the US zones + UTC. */
const TZ_OPTIONS: { zone: string; label: string }[] = [
  { zone: LOCAL_TZ, label: `Local · ${LOCAL_TZ.split('/').pop()?.replace('_', ' ')}` },
  { zone: 'America/Los_Angeles', label: 'Pacific (PT)' },
  { zone: 'America/Denver', label: 'Mountain (MT)' },
  { zone: 'America/Chicago', label: 'Central (CT)' },
  { zone: 'America/New_York', label: 'Eastern (ET)' },
  { zone: 'UTC', label: 'UTC' },
].filter((t, i, arr) => arr.findIndex(x => x.zone === t.zone) === i)

/** Convert a wall-clock "YYYY-MM-DDTHH:mm" interpreted in `timeZone` → epoch secs.
 *  Uses the zone's actual offset at that date (DST-correct) via Intl. */
function zonedToEpoch(local: string, timeZone: string): number {
  const [date, time] = local.split('T')
  const [y, mo, d] = date.split('-').map(Number)
  const [h, mi] = (time || '00:00').split(':').map(Number)
  const asUTC = Date.UTC(y, mo - 1, d, h, mi)
  const dtf = new Intl.DateTimeFormat('en-US', {
    timeZone, hour12: false, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit',
  })
  const p: Record<string, string> = {}
  for (const part of dtf.formatToParts(new Date(asUTC))) p[part.type] = part.value
  const tzWall = Date.UTC(+p.year, +p.month - 1, +p.day, +(p.hour === '24' ? '0' : p.hour), +p.minute, +p.second)
  const offset = tzWall - asUTC // ms the zone is ahead of UTC at that instant
  return Math.floor((asUTC - offset) / 1000)
}

/**
 * Schedule-send affordance for a draft card. Shows a "Schedule" button that opens
 * a datetime picker; once scheduled, a pill with the time + a cancel ✕. The
 * backend fires it via the same Send path, so edits made before then are
 * included. Works for email + chat drafts alike.
 */
export function ScheduleControl({
  taskNumber,
  draftId,
  disabled,
  initialScheduledAt = null,
  suggestedAt = null,
  onScheduledChange,
  beforeSchedule,
}: {
  taskNumber: number | string
  draftId: string
  disabled?: boolean
  initialScheduledAt?: number | null
  /** A time Neo pre-filled (epoch secs). When set and nothing's scheduled yet,
   *  the collapsed control shows a one-tap "Schedule · <time>" button so the
   *  user arms the pre-set launch time with a single approving click; the modal
   *  (for a custom time) opens pre-filled to this value. */
  suggestedAt?: number | null
  onScheduledChange?: (at: number | null) => void
  /** Saves pending edits and returns what the card displays, which is what the
   *  tap approves. Throws when an edit could not be saved. */
  beforeSchedule: () => Promise<DraftSendSnapshot>
}) {
  const [scheduledAt, setScheduledAt] = useState<number | null>(initialScheduledAt)
  // The parent hydrates the real schedule from the server AFTER mount (status
  // poll) — a useState initializer alone would miss it and the pill would
  // stay hidden for an already-scheduled draft (reload/remount).
  useEffect(() => {
    setScheduledAt(initialScheduledAt ?? null)
  }, [initialScheduledAt])
  const [open, setOpen] = useState(false)
  const [when, setWhen] = useState(() =>
    suggestedAt ? epochToLocalInput(suggestedAt) : tomorrow9(),
  )
  // Keep the picker default in sync if the suggestion arrives/changes after mount.
  useEffect(() => {
    if (suggestedAt) setWhen(epochToLocalInput(suggestedAt))
  }, [suggestedAt])
  const [tz, setTz] = useState(LOCAL_TZ)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const doScheduleAt = async (epoch: number) => {
    if (!epoch || epoch * 1000 < Date.now() + 30_000) {
      setErr('Pick a time in the future')
      return
    }
    setBusy(true)
    setErr(null)
    try {
      const r = await scheduleDraft(taskNumber, draftId, epoch, await beforeSchedule())
      setScheduledAt(r.scheduled_at)
      setOpen(false)
      onScheduledChange?.(r.scheduled_at)
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Could not schedule')
      setOpen(true) // the one-tap button has no place of its own for the reason
      if (e instanceof ApiError && e.code === 'card_changed') {
        window.dispatchEvent(new CustomEvent('echo-thread-reload'))
      }
    } finally {
      setBusy(false)
    }
  }

  const doSchedule = () => doScheduleAt(zonedToEpoch(when, tz))

  const doCancel = async () => {
    setBusy(true)
    setErr(null)
    try {
      await cancelScheduledDraft(taskNumber, draftId)
      setScheduledAt(null)
      onScheduledChange?.(null)
    } catch (e) {
      // Still planned: say so, it can go out.
      setErr(e instanceof Error ? e.message : 'Could not cancel')
    } finally {
      setBusy(false)
    }
  }

  if (scheduledAt) {
    return (
      <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-pill bg-blue/15 px-2.5 py-1 text-2xs font-medium text-blue">
        <Clock size={12} weight="bold" /> Scheduled · {fmt(scheduledAt)}
        <button
          type="button"
          onClick={doCancel}
          disabled={busy}
          aria-label="Cancel scheduled send"
          className="ml-0.5 rounded-full p-0.5 transition-colors hover:bg-blue/20 hover:text-red"
        >
          <X size={11} weight="bold" />
        </button>
        {err ? <span role="alert" className="whitespace-normal text-red">{err}</span> : null}
      </span>
    )
  }

  return (
    <>
      {suggestedAt ? (
        // Pre-set launch time: one approving tap arms it; the small clock opens
        // the modal (pre-filled) to pick a different time.
        <span className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap">
          <button
            type="button"
            disabled={disabled || busy}
            onClick={() => void doScheduleAt(suggestedAt)}
            className="inline-flex items-center gap-1.5 rounded-pill bg-blue/15 px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-blue transition-colors hover:bg-blue/25 disabled:opacity-50"
          >
            {busy ? <CircleNotch size={14} weight="bold" className="animate-spin" /> : <Clock size={14} weight="bold" />}
            Schedule · {fmt(suggestedAt)}
          </button>
          <button
            type="button"
            disabled={disabled}
            onClick={() => setOpen(true)}
            aria-label="Pick a different time"
            title="Pick a different time"
            className="rounded-full p-1 text-ink-muted transition-colors hover:bg-bubble hover:text-ink disabled:opacity-50"
          >
            <PencilSimple size={13} weight="bold" />
          </button>
        </span>
      ) : (
        <button
          type="button"
          disabled={disabled}
          onClick={() => setOpen(true)}
          className="inline-flex items-center gap-1.5 rounded-pill px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink-muted transition-colors hover:bg-bubble hover:text-ink disabled:opacity-50"
        >
          <Clock size={14} weight="bold" /> Schedule
        </button>
      )}
      {/* Portal modal — the draft card is overflow-hidden, so an in-card popover
          got clipped. A centered dialog never clips. */}
      {open &&
        createPortal(
          <div
            className="va-fixed fixed inset-0 z-[100] flex items-center justify-center bg-black/40 p-4 backdrop-blur-sm"
            onClick={() => setOpen(false)}
          >
            <div
              // role=dialog: hands-free voice finds what a press opened and
              // reads ITS options (lib/cardControls newPopup).
              role="dialog"
              aria-modal="true"
              aria-label="Schedule send"
              className="va-cap w-full max-w-[20rem] overflow-y-auto rounded-card border border-line bg-paper p-4 shadow-soft"
              onClick={e => e.stopPropagation()}
            >
              <div className="mb-2 flex items-center gap-2 text-[15px] font-medium text-ink">
                <Clock size={16} weight="bold" className="text-blue" /> Schedule send
              </div>
              <label className="mb-1 block text-2xs uppercase tracking-wide text-ink-muted">
                Send at
              </label>
              <input
                type="datetime-local"
                value={when}
                onChange={e => setWhen(e.target.value)}
                className="w-full rounded-card border border-line bg-canvas px-2 py-2 text-[14px] text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
              />
              <label className="mb-1 mt-2.5 block text-2xs uppercase tracking-wide text-ink-muted">
                Timezone
              </label>
              <select
                value={tz}
                onChange={e => setTz(e.target.value)}
                className="w-full rounded-card border border-line bg-canvas px-2 py-2 text-[14px] text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
              >
                {TZ_OPTIONS.map(o => (
                  <option key={o.zone} value={o.zone}>
                    {o.label}
                  </option>
                ))}
              </select>
              {err && <p className="mt-1.5 text-2xs text-red">{err}</p>}
              <div className="mt-3 flex items-center justify-end gap-3">
                <button
                  type="button"
                  onClick={() => setOpen(false)}
                  className="text-2xs font-medium uppercase tracking-wide text-ink-muted hover:text-ink"
                >
                  Cancel
                </button>
                <AccentButton weight="medium" uppercase onClick={doSchedule}
                  disabled={busy}>
                  {busy ? <CircleNotch size={12} weight="bold" className="animate-spin" /> : <Clock size={12} weight="bold" />}
                  Schedule send
                </AccentButton>
              </div>
            </div>
          </div>,
          document.body,
        )}
    </>
  )
}
