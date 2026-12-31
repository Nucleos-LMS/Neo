/**
 * Card docking between the thread, the pin tray and a popped-out window
 * (the owner: browser and sign-in cards get "open in tray", "pop
 * out into its own window", and "pop back in -> top of the tray, tray opens").
 *
 * The tray ORDER is the server's: POST /api/pins re-inserts a pointer at the
 * head, so "pop back in" is simply a re-pin. The popped-out window does that
 * re-pin itself (it works even when the thread window was closed), then tells
 * every open Neo window over a BroadcastChannel so the one showing that thread
 * refreshes its pins and opens the tray.
 */
export const DOCK_OPEN_EVENT = 'echo:pin-dock-open'
const CHANNEL = 'echo-card-dock'

export type PopInMessage = { type: 'pop-in'; task: number; cardId: string }

const APP_BASE = (import.meta.env.BASE_URL || '/').replace(/\/$/, '')

/** Ask the pin dock in THIS window to open (never toggles closed). */
export function openDock(): void {
  window.dispatchEvent(new Event(DOCK_OPEN_EVENT))
}

export function popoutPath(task: number | string, cardId: string): string {
  return `${APP_BASE}/popout/${Number(task)}/${encodeURIComponent(cardId)}`
}

/** Parse a popout URL path; null when the path is not one. */
export function parsePopoutPath(
  pathname: string,
): { task: number; cardId: string } | null {
  const m = pathname.match(/\/popout\/(\d+)\/([^/]+)\/?$/)
  if (!m) return null
  const task = Number(m[1])
  let cardId = ''
  try {
    cardId = decodeURIComponent(m[2])
  } catch {
    return null
  }
  return task > 0 && cardId ? { task, cardId } : null
}

/** Open the card in its own window. One window per card: popping the same
 *  card out twice focuses the existing window instead of stacking a second. */
export function popOut(task: number | string, cardId: string): Window | null {
  const name = `echo-card-${Number(task)}-${cardId.replace(/[^A-Za-z0-9_-]/g, '_')}`
  const w = window.open(popoutPath(task, cardId), name, 'width=760,height=680')
  try {
    w?.focus()
  } catch {
    /* cross-window focus can be refused; the window still opened */
  }
  return w
}

function channel(): BroadcastChannel | null {
  try {
    return typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel(CHANNEL)
  } catch {
    return null
  }
}

export function announcePopIn(task: number, cardId: string): void {
  const msg: PopInMessage = { type: 'pop-in', task, cardId }
  const bc = channel()
  if (bc) {
    bc.postMessage(msg)
    bc.close()
  }
  // Same-origin opener as a fallback (no BroadcastChannel, e.g. old Safari).
  try {
    window.opener?.postMessage(msg, window.location.origin)
  } catch {
    /* opener gone or cross-origin */
  }
}

/** Subscribe to pop-in announcements from popped-out windows. */
export function onPopIn(fn: (m: PopInMessage) => void): () => void {
  const accept = (d: unknown) => {
    const m = d as PopInMessage | null
    if (m && m.type === 'pop-in' && Number(m.task) > 0 && m.cardId) fn(m)
  }
  const bc = channel()
  if (bc) bc.onmessage = e => accept(e.data)
  const onMsg = (e: MessageEvent) => {
    if (e.origin === window.location.origin) accept(e.data)
  }
  window.addEventListener('message', onMsg)
  return () => {
    bc?.close()
    window.removeEventListener('message', onMsg)
  }
}
