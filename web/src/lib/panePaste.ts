/**
 * Paste into the right-pane browser (Avery on iPhone,
 * mid Microsoft device-code sign-in: "How come I can't paste?").
 *
 * Typing goes through a hidden input parked off-screen, and iOS only offers
 * Paste on a long-press of a VISIBLE editable, so there was no way in. The
 * pane now has a Paste button (clipboard.readText inside the tap) and, when
 * the clipboard is unavailable or denied, turns that same input into a small
 * visible field to long-press. Either way the text goes to the page as ONE
 * text input — the message the keyboard already sends.
 *
 * Pasted text is a secret as often as not (a password, a code): it is never
 * logged, stored, or put in telemetry. It only goes down the pane socket.
 */

/** The one-line hint on the visible paste field. */
export const PASTE_HINT = 'Long-press here and tap Paste'

/**
 * What to type for a clipboard string: one trailing newline dropped (copying
 * a line usually carries one, and a newline at the end would read as Enter
 * and submit the form). Never adds anything. '' = nothing to send.
 */
export function cleanPaste(raw: string | null | undefined): string {
  if (!raw) return ''
  return raw.replace(/\r?\n$/, '')
}

/** Read the clipboard, or null when the browser can't / the person said no. */
export async function readClipboard(): Promise<string | null> {
  const clip = typeof navigator !== 'undefined' ? navigator.clipboard : undefined
  if (!clip || typeof clip.readText !== 'function') return null
  try {
    return await clip.readText()
  } catch {
    return null
  }
}
