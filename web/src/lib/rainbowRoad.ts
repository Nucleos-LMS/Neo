import { useSyncExternalStore } from 'react'

/**
 * RAINBOW ROAD (Avery: "Full autopilot should have a sub rainbow
 * road settings, off by default").
 *
 * The rolling rainbow behind a Full Autopilot thread (TaskChatPage) is opt-in.
 * Per-user setting `rainbow_road`, default OFF, stored server-side (PATCH
 * /api/settings) and mirrored into localStorage like lib/collapseReminders so
 * the thread knows before /api/settings answers and a flip in Settings
 * reaches an open thread immediately. Absent key = OFF.
 */
const KEY = 'echo.rainbowRoad.v1'
const listeners = new Set<() => void>()

export function rainbowRoadSetting(): boolean {
  try {
    return localStorage.getItem(KEY) === '1'
  } catch {
    return false
  }
}

export function cacheRainbowRoad(on: boolean | null | undefined): void {
  const next = on === true
  try {
    localStorage.setItem(KEY, next ? '1' : '0')
  } catch {
    /* private mode: the default (off) applies */
  }
  listeners.forEach(fn => fn())
}

function subscribe(fn: () => void): () => void {
  listeners.add(fn)
  return () => { listeners.delete(fn) }
}

/** Live: re-renders when Settings flips it. */
export function useRainbowRoad(): boolean {
  return useSyncExternalStore(subscribe, rainbowRoadSetting, () => false)
}
