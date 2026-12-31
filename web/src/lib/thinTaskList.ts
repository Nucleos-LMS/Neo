import { useCallback, useEffect, useSyncExternalStore } from 'react'
import { getSettings, updateSettings } from './api'

/* Thin task list: "an option to toggle on thin mode where
 * each thread line in the tasks list is like only as tall as a Gmail email in
 * the list view".
 *
 * The preference lives on the person (user_settings.task_list_thin) so it
 * follows them across devices; localStorage mirrors it so the very first paint
 * is already the right density (no fat-then-thin jump while settings load),
 * and stands in on its own when the server can't be reached. */

const KEY = 'echo-task-thin'
const listeners = new Set<() => void>()
let reconciled = false

function read(): boolean {
  try {
    return localStorage.getItem(KEY) === '1'
  } catch {
    return false
  }
}

function write(on: boolean): void {
  if (on === read()) return
  try {
    localStorage.setItem(KEY, on ? '1' : '0')
  } catch {
    /* blocked storage: the toggle still works for this page view */
  }
  listeners.forEach(fn => fn())
}

function subscribe(fn: () => void): () => void {
  listeners.add(fn)
  return () => { listeners.delete(fn) }
}

/** Test hook: forget that the server value was already adopted. */
export function resetThinTaskListSync(): void {
  reconciled = false
}

/** [thin, setThin]. Server wins once per page load; a toggle writes both. */
export function useThinTaskList(): [boolean, (on: boolean) => void] {
  const thin = useSyncExternalStore(subscribe, read, () => false)
  useEffect(() => {
    if (reconciled) return
    reconciled = true
    getSettings()
      .then(r => {
        const v = r?.settings?.task_list_thin
        if (typeof v === 'boolean') write(v)
      })
      .catch(() => { /* offline / older server: localStorage stands */ })
  }, [])
  const set = useCallback((on: boolean) => {
    write(on)
    updateSettings({ task_list_thin: on }).catch(() => { /* kept locally */ })
  }, [])
  return [thin, set]
}
