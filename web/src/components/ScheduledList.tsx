import { useCallback, useEffect, useState } from 'react'
import { neoLinkProps } from './LinkLongPress'
import { useNavigate } from 'react-router-dom'
import clsx from 'clsx'
import {
  ArrowsClockwise,
  Clock,
  Pause,
  Play,
  Trash,
} from '@phosphor-icons/react'
import { SwipeableRow } from './SwipeableRow'
import {
  getReminders,
  getScheduledJobs,
  type ScheduledJob,
  updateReminder,
  cancelReminder,
  type Reminder,
  type ReminderPatch,
} from '../lib/api'

/**
 * The Scheduled tab of the task list: every recurring or
 * future-dated thing Neo will do, each row saying its schedule in words,
 * tap-to-edit in place. Rendered by TaskListPage under ?view=scheduled.
 *
 * Editing keeps the engine's wall-clock discipline: the date+time inputs are
 * the reminder's OWN zone's wall clock (converted here via Intl, never via
 * the browser's zone), and save sends a naive local ISO + leaves tz alone,
 * so "9am" stays 9am across DST no matter where the browser is.
 */

const REPEAT_OPTIONS: { value: string; label: string }[] = [
  { value: '', label: 'Once' },
  { value: 'daily', label: 'Daily' },
  { value: 'weekdays', label: 'Weekdays' },
  { value: 'weekly', label: 'Weekly' },
  { value: 'monthly', label: 'Monthly' },
  { value: 'yearly', label: 'Yearly' },
]

/** The reminder's next_at as ITS zone's wall clock, shaped for the inputs. */
function wallClock(epochSecs: number, tz: string): { date: string; time: string } {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat('en-CA', {
      timeZone: tz,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    })
      .formatToParts(new Date(epochSecs * 1000))
      .map(p => [p.type, p.value]),
  )
  // en-CA gives YYYY-MM-DD ordering; hour "24" is midnight in some engines.
  const hour = parts.hour === '24' ? '00' : parts.hour
  return {
    date: `${parts.year}-${parts.month}-${parts.day}`,
    time: `${hour}:${parts.minute}`,
  }
}

/** Short zone tag for display ("PDT") without hand-maintaining a table. */
function zoneAbbrev(tz: string): string {
  try {
    return (
      new Intl.DateTimeFormat('en-US', { timeZone: tz, timeZoneName: 'short' })
        .formatToParts(new Date())
        .find(p => p.type === 'timeZoneName')?.value ?? tz
    )
  } catch {
    return tz
  }
}

/** Neo's own jobs (E1) — rendered above the person's reminders. A failed
 *  job is a dashboard fact here instead of a silent systemd state. */
function NeoJobs() {
  const [jobs, setJobs] = useState<ScheduledJob[] | null>(null)
  useEffect(() => {
    const ctrl = new AbortController()
    getScheduledJobs(ctrl.signal)
      .then(r => setJobs(r.jobs ?? []))
      .catch(() => { if (!ctrl.signal.aborted) setJobs([]) })
    return () => ctrl.abort()
  }, [])
  if (!jobs || jobs.length === 0) return null
  const tone = (s: ScheduledJob['state']) =>
    s === 'ok' ? 'text-green' : s === 'paused' || s === 'never' ? 'text-ink-muted' : 'text-orange'
  const label = (j: ScheduledJob) =>
    j.state === 'ok' ? `OK · ${j.last_run}`
    : j.state === 'paused' ? 'Paused'
    : j.state === 'never' ? 'Not run yet'
    : j.state === 'stale' ? `Stale · last ${j.last_run}`
    : `${j.state === 'timeout' ? 'Timed out' : 'Failed'} · ${j.last_run}`
  return (
    <section className="mx-auto max-w-[64rem] px-4 pt-4 sm:px-8">
      <div className="mb-1 text-2xs uppercase tracking-wide text-ink-muted">Neo's own schedules</div>
      <ul className="divide-y divide-line">
        {jobs.map(j => (
          <li key={j.slug} className={clsx('flex items-start gap-3 py-3', !j.enabled && 'opacity-60')}>
            <span className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-card bg-bubble">
              <ArrowsClockwise size={18} weight="duotone" className="text-blue" />
            </span>
            <div className="min-w-0 flex-1">
              <div className="text-2xs uppercase tracking-wide text-ink-muted">
                <span className="font-medium normal-case tracking-normal text-blue">{j.schedule}</span>
              </div>
              <p className="mt-0.5 text-[15px] font-medium text-ink">{j.display_name}</p>
              <div className={clsx('mt-0.5 text-[13px]', tone(j.state))}>
                {label(j)}
                {j.last_duration_ms != null && j.state !== 'never' && (
                  <span className="text-ink-muted"> · {Math.round(j.last_duration_ms / 1000)}s</span>
                )}
              </div>
              {j.last_error && j.state !== 'ok' && (
                <p className="mt-0.5 line-clamp-2 text-[12px] text-ink-muted">{j.last_error}</p>
              )}
            </div>
          </li>
        ))}
      </ul>
    </section>
  )
}

export function ScheduledList() {
  const [rows, setRows] = useState<Reminder[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [openId, setOpenId] = useState<number | null>(null)
  const navigate = useNavigate()

  const load = useCallback((signal?: AbortSignal) => {
    return getReminders(signal)
      .then(r => {
        setRows(r.reminders ?? [])
        setError(null)
      })
      .catch(e => {
        if (signal?.aborted) return
        setError(e instanceof Error ? e.message : 'Failed to load schedules')
      })
  }, [])

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal)
    return () => ctrl.abort()
  }, [load])

  const applyPatch = async (id: number, patch: ReminderPatch) => {
    const { reminder } = await updateReminder(id, patch)
    setRows(prev => (prev ? prev.map(r => (r.id === id ? reminder : r)) : prev))
    return reminder
  }

  const handleDelete = async (id: number) => {
    setRows(prev => (prev ? prev.filter(r => r.id !== id) : prev))
    try {
      await cancelReminder(id)
    } catch {
      load()
    }
  }

  if (error) {
    return (
      <div className="mx-auto max-w-[64rem] px-4 py-16 text-center sm:px-8">
        <p className="text-[15px] font-medium text-ink">Couldn't load schedules</p>
        <p className="mt-1 text-[13px] text-ink-muted">{error}</p>
      </div>
    )
  }
  if (rows === null) {
    return (
      <div className="mx-auto max-w-[64rem] px-4 py-8 text-center text-2xs text-ink-muted sm:px-8">
        Loading…
      </div>
    )
  }
  if (rows.length === 0) {
    return (
      <>
      <NeoJobs />
      <div className="mx-auto max-w-[64rem] px-4 py-16 text-center sm:px-8">
        <p className="text-[15px] font-medium text-ink">Nothing scheduled</p>
        <p className="mt-1 text-[13px] text-ink-muted">
          Ask Neo for anything recurring ("check this every Monday") and it'll show up here.
        </p>
      </div>
      </>
    )
  }

  return (
    <>
      <NeoJobs />
      <ul className="mx-auto max-w-[64rem] divide-y divide-line px-4 sm:px-8">
        {rows.map(r => (
          <li key={r.id}>
            <SwipeableRow
              onOpen={() => setOpenId(openId === r.id ? null : r.id)}
              onDelete={() => handleDelete(r.id)}
            >
              <div
                className={clsx(
                  'group flex w-full cursor-pointer items-start gap-3 py-4 text-left transition-colors hover:bg-bubble/40',
                  r.status === 'paused' && 'opacity-60',
                )}
              >
                <span className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-card bg-bubble">
                  {r.repeat_rule ? (
                    <ArrowsClockwise size={18} weight="duotone" className="text-blue" />
                  ) : (
                    <Clock size={18} weight="duotone" className="text-orange" />
                  )}
                </span>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 text-2xs uppercase tracking-wide text-ink-muted tnum">
                    <span className="font-medium normal-case tracking-normal text-blue">
                      {r.schedule}
                    </span>
                    {r.status === 'paused' && (
                      <span className="rounded-pill bg-orange-soft px-1.5 py-0.5 font-medium normal-case tracking-normal text-orange-deep">
                        Paused
                      </span>
                    )}
                  </div>
                  <p className="mt-0.5 line-clamp-2 text-[15px] font-medium text-ink">
                    {r.text}
                  </p>
                  <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[13px] text-ink-soft">
                    <span>Next: {r.when}</span>
                    {r.task_number != null && (
                      <button
                        type="button"
                        onClick={e => {
                          e.stopPropagation()
                          navigate(`/tasks/${r.task_number}`)
                        }}
                        {...neoLinkProps(`/tasks/${r.task_number}`, `Thread #${r.task_number}`)}
                        className="rounded-pill bg-bubble px-2 py-0.5 font-mono text-2xs text-ink-soft hover:text-ink"
                      >
                        #{r.task_number}
                      </button>
                    )}
                  </div>
                </div>
              </div>
            </SwipeableRow>
            {openId === r.id && (
              <ScheduleEditor
                reminder={r}
                onSave={patch => applyPatch(r.id, patch)}
                onDelete={() => handleDelete(r.id)}
                onClose={() => setOpenId(null)}
              />
            )}
          </li>
        ))}
      </ul>
      <div className="mx-auto max-w-[64rem] px-4 py-12 text-center text-2xs text-ink-muted sm:px-8">
        {rows.length} scheduled · tap a row to edit
      </div>
    </>
  )
}

function ScheduleEditor({
  reminder,
  onSave,
  onDelete,
  onClose,
}: {
  reminder: Reminder
  onSave: (patch: ReminderPatch) => Promise<Reminder>
  onDelete: () => void
  onClose: () => void
}) {
  const wc = wallClock(reminder.next_at, reminder.tz)
  const [text, setText] = useState(reminder.text)
  const [date, setDate] = useState(wc.date)
  const [time, setTime] = useState(wc.time)
  // A custom every:N rule the picker doesn't offer stays selectable as-is.
  const knownRule = REPEAT_OPTIONS.some(o => o.value === (reminder.repeat_rule ?? ''))
  const [repeat, setRepeat] = useState(reminder.repeat_rule ?? '')
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const dirty =
    text !== reminder.text ||
    date !== wc.date ||
    time !== wc.time ||
    repeat !== (reminder.repeat_rule ?? '')

  const save = async () => {
    setSaving(true)
    setErr(null)
    const patch: ReminderPatch = {}
    if (text !== reminder.text) patch.text = text
    if (date !== wc.date || time !== wc.time) patch.when_local = `${date}T${time}:00`
    if (repeat !== (reminder.repeat_rule ?? '')) patch.repeat = repeat || null
    try {
      await onSave(patch)
      onClose()
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Save failed')
    } finally {
      setSaving(false)
    }
  }

  const togglePause = async () => {
    setSaving(true)
    setErr(null)
    try {
      await onSave({ paused: reminder.status !== 'paused' })
      onClose()
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Update failed')
    } finally {
      setSaving(false)
    }
  }

  const inputCls =
    'rounded-card border border-line bg-paper px-2.5 py-1.5 text-[14px] text-ink focus:border-line2 focus:outline-none focus:ring-2 focus:ring-blue/30'

  return (
    <div className="mb-4 rounded-card border border-line bg-paper p-4">
      <label className="block text-2xs font-medium uppercase tracking-wide text-ink-muted">
        What Neo does
        <textarea
          value={text}
          onChange={e => setText(e.target.value)}
          rows={3}
          className={clsx(inputCls, 'mt-1 w-full resize-y normal-case tracking-normal')}
        />
      </label>
      <div className="mt-3 flex flex-wrap items-end gap-3">
        <label className="block text-2xs font-medium uppercase tracking-wide text-ink-muted">
          Repeats
          <select
            value={repeat}
            onChange={e => setRepeat(e.target.value)}
            className={clsx(inputCls, 'mt-1 block normal-case tracking-normal')}
          >
            {REPEAT_OPTIONS.map(o => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
            {!knownRule && (
              <option value={reminder.repeat_rule ?? ''}>
                {reminder.schedule}
              </option>
            )}
          </select>
        </label>
        <label className="block text-2xs font-medium uppercase tracking-wide text-ink-muted">
          {repeat ? 'Starting' : 'On'}
          <input
            type="date"
            value={date}
            onChange={e => setDate(e.target.value)}
            className={clsx(inputCls, 'mt-1 block normal-case tracking-normal')}
          />
        </label>
        <label className="block text-2xs font-medium uppercase tracking-wide text-ink-muted">
          At
          <input
            type="time"
            value={time}
            onChange={e => setTime(e.target.value)}
            className={clsx(inputCls, 'mt-1 block normal-case tracking-normal')}
          />
        </label>
        <span className="pb-2 text-2xs text-ink-muted">{zoneAbbrev(reminder.tz)}</span>
      </div>
      {err && <p className="mt-2 text-[13px] text-red">{err}</p>}
      <div className="mt-4 flex items-center gap-2">
        <button
          type="button"
          onClick={save}
          disabled={!dirty || saving}
          className="rounded-pill bg-ink px-3.5 py-1.5 text-2xs font-medium text-canvas transition hover:brightness-110 disabled:opacity-40"
        >
          Save
        </button>
        <button
          type="button"
          onClick={togglePause}
          disabled={saving}
          className="inline-flex items-center gap-1.5 rounded-pill bg-bubble px-3.5 py-1.5 text-2xs font-medium text-ink-soft transition hover:text-ink disabled:opacity-40"
        >
          {reminder.status === 'paused' ? (
            <>
              <Play size={12} weight="fill" /> Resume
            </>
          ) : (
            <>
              <Pause size={12} weight="fill" /> Pause
            </>
          )}
        </button>
        <button
          type="button"
          onClick={onClose}
          className="rounded-pill px-3 py-1.5 text-2xs font-medium text-ink-muted hover:text-ink"
        >
          Cancel
        </button>
        <button
          type="button"
          onClick={onDelete}
          disabled={saving}
          className="ml-auto inline-flex items-center gap-1.5 rounded-pill px-3 py-1.5 text-2xs font-medium text-red transition hover:bg-red/10 disabled:opacity-40"
        >
          <Trash size={12} weight="bold" /> Delete
        </button>
      </div>
    </div>
  )
}
