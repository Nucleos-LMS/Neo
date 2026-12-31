// Tiny stale-while-revalidate cache for instant back/forward navigation.
//
// The SPA re-mounts each page on every route change, so without this every
// "back to list" or "re-open task" refetched from scratch (slow — the task list
// payload is heavy). This module-level cache survives route changes within the
// session (cleared on a full page reload), letting a page render its last-known
// data INSTANTLY while it revalidates in the background.
type Entry = { data: unknown }

const store = new Map<string, Entry>()

export function getCached<T>(key: string): T | undefined {
  const e = store.get(key)
  return e ? (e.data as T) : undefined
}

export function setCached<T>(key: string, data: T): void {
  store.set(key, { data })
}

export function invalidateCached(key: string): void {
  store.delete(key)
}
