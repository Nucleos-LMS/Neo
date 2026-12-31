/**
 * "Ask Neo" from inside an app — the pieces that need no React.
 *
 * An app runs in a CROSS-ORIGIN iframe on its own host. It may ask Neo's page
 * to open the Ask Neo panel with a question by posting
 *   window.parent.postMessage({ type: 'neo:ask', text: '…' }, '*')
 * and Neo honours it ONLY when the message comes from that exact iframe
 * (event.source) AND from the app's own origin (the origin of the URL Neo
 * minted for it). Anything else — another frame, another app, a page that
 * opened Neo — is ignored.
 *
 * The text is PREFILLED into the composer, never sent: an app's code is
 * somebody else's code, and a message posted into your thread runs a turn as
 * YOU. You read it and press Send.
 */

export const ASK_MESSAGE_TYPE = 'neo:ask'
const MAX_ASK_CHARS = 2000

/** The origin the app was launched on, or null for a URL that isn't one. */
export function appOrigin(appUrl: string | undefined | null): string | null {
  if (!appUrl) return null
  try {
    const u = new URL(appUrl, typeof window !== 'undefined' ? window.location.href : undefined)
    if (u.protocol !== 'https:' && u.protocol !== 'http:') return null
    return u.origin
  } catch {
    return null
  }
}

/** The question carried by a postMessage from the app, or null when the
 *  message must be ignored (wrong origin, wrong frame, wrong shape). */
export function askFromAppMessage(
  ev: Pick<MessageEvent, 'origin' | 'data' | 'source'>,
  appUrl: string | undefined | null,
  frameWindow: unknown,
): string | null {
  const expected = appOrigin(appUrl)
  if (!expected || ev.origin !== expected) return null
  if (!frameWindow || ev.source !== frameWindow) return null
  const d = ev.data as { type?: unknown; text?: unknown } | null
  if (!d || typeof d !== 'object' || d.type !== ASK_MESSAGE_TYPE) return null
  const text = typeof d.text === 'string' ? d.text.trim() : ''
  return text.slice(0, MAX_ASK_CHARS)
}

/** Put ``text`` into a thread's composer draft (the Composer restores its
 *  draft from this key on mount). Never sends, and never clobbers a draft the
 *  person already typed — same rule as the composer's own insert event.
 *  Returns whether the text was placed. */
export function prefillComposer(taskNumber: number, text: string): boolean {
  if (!text) return false
  try {
    const key = `echo-compose:task-${taskNumber}`
    if ((localStorage.getItem(key) ?? '').trim()) return false
    localStorage.setItem(key, text)
    return true
  } catch {
    /* storage full / blocked — the panel still opens */
    return false
  }
}
