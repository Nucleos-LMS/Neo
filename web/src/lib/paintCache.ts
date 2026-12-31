// Paint-from-last-state cache (Avery: "it should be showing its
// last state since login while loading the new state then refreshing").
//
// Home, Apps and every dashboard card used to start from `null` on every
// mount and every page load, so the first thing anyone saw was a skeleton —
// the Anthropic spend card sat blank for seconds, and an app tile could not
// be tapped until /api/org/apps answered. This module persists the last
// DATA each surface rendered (not HTML: re-rendering from data is what keeps
// the card interactive) and seeds the next mount from it synchronously, so
// the first frame is the last state and the fetch quietly replaces it.
//
// Scope = "since login". Entries are namespaced by the signed-in account
// (multi-account browsers keep one snapshot per account) and wiped:
//   - all accounts: on Sign out, and on any 401 (the session is gone);
//   - one account: when that account is signed out from the account menu.
// The active account is learned from /api/me; until it is known (the very
// first load after login) nothing is read, so one account can never paint
// another's data.
//
// localStorage, not IndexedDB, because the read has to be SYNCHRONOUS to
// beat the first paint. Oversized or unwritable entries are skipped — the
// cache is an accelerator, never a source of truth.
import { useCallback, useEffect, useRef, useState, type SetStateAction } from 'react'

// Bump the version when a cached payload's SHAPE changes incompatibly: a
// snapshot written by an older build paints before the new build's first
// fetch, so a removed/renamed field would be read off stale data. Render
// code that paints from here should also read optional fields defensively.
const PREFIX = 'neo.paint.v1.'
const ACTIVE = `${PREFIX}active`
/** Per-entry cap. A huge inbox payload should not evict everything else. */
const MAX_ENTRY_CHARS = 512 * 1024

const mem = new Map<string, unknown>()

function ls(): Storage | null {
  try {
    return typeof window !== 'undefined' ? window.localStorage : null
  } catch {
    return null
  }
}

let activeUser: string | null = (() => {
  try {
    return ls()?.getItem(ACTIVE) || null
  } catch {
    return null
  }
})()

const userPrefix = (email: string) => `${PREFIX}u.${email.toLowerCase()}.`

function fullKey(key: string): string | null {
  return activeUser ? `${userPrefix(activeUser)}${key}` : null
}

/** Called with /api/me's email. A different account than last time just moves
 *  the pointer: that account's own snapshot (if any) is what paints next. */
export function notePaintUser(email: string | null | undefined): void {
  const e = (email || '').trim().toLowerCase()
  if (!e || e === activeUser) return
  activeUser = e
  mem.clear()
  try {
    ls()?.setItem(ACTIVE, e)
  } catch {
    /* ok */
  }
}

/** Wipe one account's snapshot (or, with no email, every account's). */
export function clearPaintCache(email?: string | null): void {
  const s = ls()
  mem.clear()
  const scope = email ? userPrefix(email) : PREFIX
  if (!email || (activeUser && email.toLowerCase() === activeUser)) activeUser = null
  if (!s) return
  try {
    const doomed: string[] = []
    for (let i = 0; i < s.length; i++) {
      const k = s.key(i)
      if (k && k.startsWith(scope)) doomed.push(k)
    }
    if (!email) doomed.push(ACTIVE)
    else if (s.getItem(ACTIVE) === email.toLowerCase()) doomed.push(ACTIVE)
    doomed.forEach(k => s.removeItem(k))
  } catch {
    /* ok */
  }
}

export function readPaint<T>(key: string): T | undefined {
  const k = fullKey(key)
  if (!k) return undefined
  if (mem.has(k)) return mem.get(k) as T
  try {
    const raw = ls()?.getItem(k)
    if (raw == null) return undefined
    const v = JSON.parse(raw) as T
    mem.set(k, v)
    return v
  } catch {
    return undefined
  }
}

export function writePaint<T>(key: string, value: T): void {
  const k = fullKey(key)
  if (!k) return
  mem.set(k, value)
  try {
    const raw = JSON.stringify(value)
    if (raw.length > MAX_ENTRY_CHARS) {
      ls()?.removeItem(k)
      return
    }
    ls()?.setItem(k, raw)
  } catch {
    // Quota or private mode: keep the in-memory copy, drop the disk one.
    try {
      ls()?.removeItem(k)
    } catch {
      /* ok */
    }
  }
}

/**
 * `useState`, seeded from the last state this surface rendered for the
 * signed-in account, and persisting every non-null update. Use it for the
 * DATA a card renders — never for UI-only state (expanded rows, busy flags).
 *
 * `null`/`undefined` updates are not persisted: a failed read or a reset to
 * "loading" must not erase the last good state.
 */
export function usePaintState<T>(
  key: string,
  initial: T,
): [T, (next: SetStateAction<T>) => void, boolean] {
  const seeded = readPaint<T>(key)
  const [value, setValue] = useState<T>(seeded !== undefined ? seeded : initial)
  // `fresh` = this mount has seen a live value, not just the cached one.
  const [fresh, setFresh] = useState(false)
  const keyRef = useRef(key)
  keyRef.current = key
  const set = useCallback((next: SetStateAction<T>) => {
    setFresh(true)
    setValue(prev => {
      const v = typeof next === 'function' ? (next as (p: T) => T)(prev) : next
      if (v !== null && v !== undefined) writePaint(keyRef.current, v)
      return v
    })
  }, [])
  // A key change (app card re-pointed at another slug) re-seeds.
  const lastKey = useRef(key)
  useEffect(() => {
    if (lastKey.current === key) return
    lastKey.current = key
    const s = readPaint<T>(key)
    setValue(s !== undefined ? s : initial)
    setFresh(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key])
  return [value, set, fresh]
}
