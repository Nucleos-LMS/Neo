/**
 * Copy OUT of the right-pane browser (Avery on iPhone:
 * "the in session browser copy doesn't copy into this Neo client").
 *
 * A Copy button in the pane's page writes to the clipboard of the machine the
 * browser RUNS on (his Mac over the bridge, or the server), never the device
 * looking at the pane. The server now forwards what the page copied as
 * {t:'clipboard', text}; the pane offers "Copy to this device", because iOS
 * only lets a page write the clipboard inside a tap.
 *
 * The text is a secret as often as not (a token, a password): it is never
 * logged, stored, rendered, or put in telemetry, and it is dropped from memory
 * as soon as it is copied or the offer expires.
 */

/** How long the offer stays up before the text is dropped. */
export const COPY_OFFER_MS = 120_000

/** Write text to this device's clipboard; false when the browser refuses. */
export async function writeClipboard(text: string): Promise<boolean> {
  const clip = typeof navigator !== 'undefined' ? navigator.clipboard : undefined
  if (clip && typeof clip.writeText === 'function') {
    try {
      await clip.writeText(text)
      return true
    } catch {
      /* fall through to the legacy path */
    }
  }
  // Legacy path (older iOS, http origins): a selected off-screen textarea.
  try {
    const ta = document.createElement('textarea')
    ta.value = text
    ta.setAttribute('readonly', '')
    ta.style.position = 'fixed'
    ta.style.top = '-1000px'
    ta.style.fontSize = '16px'
    document.body.appendChild(ta)
    ta.select()
    ta.setSelectionRange(0, text.length)
    const ok = document.execCommand('copy')
    document.body.removeChild(ta)
    return ok
  } catch {
    return false
  }
}

/** A short, non-revealing description of what was copied. */
export function describeCopy(text: string): string {
  const n = text.length
  return `${n} character${n === 1 ? '' : 's'}`
}
