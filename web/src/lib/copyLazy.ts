/**
 * Copy a value that may still have to be fetched (a vault reveal).
 *
 * Safari (iOS + macOS) refuses navigator.clipboard.writeText once the user's
 * tap has been "spent" on an await, so `await reveal(); writeText(v)` fails
 * with NotAllowedError there. The ClipboardItem form takes a PROMISE and is
 * called synchronously inside the tap, which Safari and current Chrome both
 * accept. A value already in hand goes straight to writeText.
 */
export async function copyLazy(get: () => Promise<string | null> | string | null): Promise<boolean> {
  const clip = typeof navigator !== 'undefined' ? navigator.clipboard : undefined
  if (!clip) return false
  const now = get()
  if (typeof now === 'string') {
    await clip.writeText(now)
    return true
  }
  if (now == null) return false
  const CI = (globalThis as { ClipboardItem?: typeof ClipboardItem }).ClipboardItem
  if (CI && typeof clip.write === 'function') {
    try {
      const blob = now.then(v => {
        if (v == null) throw new Error('nothing to copy')
        return new Blob([v], { type: 'text/plain' })
      })
      await clip.write([new CI({ 'text/plain': blob })])
      return true
    } catch { /* fall through to the plain path (older Chrome rejects a promise item) */ }
  }
  const v = await now
  if (v == null) return false
  await clip.writeText(v)
  return true
}
