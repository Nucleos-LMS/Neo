import { useEffect, useState } from 'react'
import clsx from 'clsx'
import { getSettings, updateSettings } from '../lib/api'
import { cacheCollapseReminders } from '../lib/collapseReminders'

/**
 * Settings → Threads → Reminders. One switch: "Collapse
 * reminders" (`collapse_reminders`, default ON). A fired reminder in a
 * thread shows as an alarm icon and expands when tapped.
 */
export function ReminderSettings() {
  const [on, setOn] = useState<boolean | null>(null)
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const ctrl = new AbortController()
    getSettings(ctrl.signal)
      .then(r => {
        const v = r.settings.collapse_reminders !== false
        setOn(v)
        cacheCollapseReminders(v)
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setOn(true)
      })
    return () => ctrl.abort()
  }, [])

  const toggle = async () => {
    if (on == null || saving) return
    const next = !on
    setSaving(true)
    setSaved(false)
    setError(null)
    try {
      const r = await updateSettings({ collapse_reminders: next })
      const v = r.settings.collapse_reminders !== false
      setOn(v)
      cacheCollapseReminders(v)
      setSaved(true)
    } catch {
      setError("Couldn't save that. Try again.")
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="mt-6 rounded-card border border-line bg-paper p-5">
      <h2 className="text-[15px] font-medium text-ink">Reminders</h2>
      <p className="mt-1 text-[13px] text-ink-muted">
        When a reminder fires in a thread, show just a small alarm icon. Tap
        it to read the reminder.
      </p>
      {on == null ? (
        <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
      ) : (
        <ul className="mt-4 divide-y divide-line">
          <li className="flex items-center justify-between gap-3 py-3">
            <div className="min-w-0">
              <span className="text-[14px] font-medium text-ink">Collapse reminders</span>
              <p className="text-[12px] text-ink-muted">Icon only, tap to expand</p>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={on}
              aria-label="Collapse reminders"
              disabled={saving}
              onClick={() => void toggle()}
              className={clsx(
                'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                on ? 'bg-echo' : 'bg-line',
                saving && 'opacity-60',
              )}
            >
              <span
                className={clsx(
                  'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                  on ? 'translate-x-6' : 'translate-x-1',
                )}
              />
            </button>
          </li>
        </ul>
      )}
      <p className="mt-3 h-4 text-[12px] text-sage-deep">{error ?? (saved ? 'Saved' : '')}</p>
    </section>
  )
}
