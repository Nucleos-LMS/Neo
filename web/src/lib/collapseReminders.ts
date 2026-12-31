import { useSyncExternalStore } from 'react'

/**
 * COLLAPSE REMINDERS (Avery: "add option on Neo
 * reminders to hide ... by default ... compressed unless you click it").
 *
 * A fired reminder chip (MessageBubble ReminderMessage) shows a one-line
 * preview and expands when tapped. Per-user setting `collapse_reminders`,
 * default ON, stored with the person's other settings (PATCH /api/settings)
 * and mirrored here into localStorage like lib/dictationAutoSend, so the
 * thread knows before /api/settings answers and a flip in Settings reaches an
 * open thread immediately. Absent key = ON (the default).
 */
const KEY = 'echo.collapseReminders.v1'
const listeners = new Set<() => void>()

export function collapseRemindersSetting(): boolean {
  try {
    return localStorage.getItem(KEY) !== '0'
  } catch {
    return true
  }
}

export function cacheCollapseReminders(on: boolean | null | undefined): void {
  // Older servers don't send the key: keep the default (ON).
  const next = on !== false
  try {
    localStorage.setItem(KEY, next ? '1' : '0')
  } catch {
    /* private mode: the default (on) applies */
  }
  listeners.forEach(fn => fn())
}

function subscribe(fn: () => void): () => void {
  listeners.add(fn)
  return () => { listeners.delete(fn) }
}

/** Live: re-renders when Settings flips it. */
export function useCollapseReminders(): boolean {
  return useSyncExternalStore(subscribe, collapseRemindersSetting, () => true)
}
