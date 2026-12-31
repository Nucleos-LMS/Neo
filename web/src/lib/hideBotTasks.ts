import { useCallback, useEffect, useSyncExternalStore } from 'react'
import { getSettings, updateSettings } from './api'
import type { BotTaskRef } from '../pages/bots/api'

/* Hide bot tasks: "option to hide bot tasks. I want to
 * toggle it on for my account, it just means they are hidden on the top level
 * not while searching tasks list".
 *
 * Same shape as thinTaskList.ts: the preference lives on the person
 * (user_settings.task_list_hide_bots) so it follows them across devices, and
 * localStorage mirrors it so the first paint is already filtered. */

const KEY = 'echo-task-hide-bots'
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
export function resetHideBotTasksSync(): void {
  reconciled = false
}

/** [hideBots, setHideBots]. Server wins once per page load; a toggle writes both. */
export function useHideBotTasks(): [boolean, (on: boolean) => void] {
  const hide = useSyncExternalStore(subscribe, read, () => false)
  useEffect(() => {
    if (reconciled) return
    reconciled = true
    getSettings()
      .then(r => {
        const v = r?.settings?.task_list_hide_bots
        if (typeof v === 'boolean') write(v)
      })
      .catch(() => { /* offline / older server: localStorage stands */ })
  }, [])
  const set = useCallback((on: boolean) => {
    write(on)
    updateSettings({ task_list_hide_bots: on }).catch(() => { /* kept locally */ })
  }, [])
  return [hide, set]
}

/** The toggle hides a bot's WORKER (team) threads only. A bot's home thread is
 *  the parent the person actually works in, so it always stays (Avery:
 *  "only hide the bot workers, keep the bot parent threads"). */
export function isBotWorker(ref: BotTaskRef | null | undefined): boolean {
  return ref?.role === 'team'
}
