/**
 * Widget app cards paint from their last loaded view (Avery:
 * "shouldn't the dashboard for Anthropic Spend be cached?").
 *
 * A widget card is the app's page on its OWN origin, so Home can't read what
 * it showed. The server injects a small script into every app HTML page that,
 * only when framed and once the page goes quiet, posts a script-free copy of
 * its view to Neo's origin (neo/web/routes/app_ui.py `_SNAPSHOT_JS`). Home
 * keeps the last copy per account in the paint cache and shows it, inert
 * (sandbox="" -> no scripts, opaque origin), over the live frame until the
 * live frame posts its own.
 */

export const SNAPSHOT_TYPE = 'neo:card-snapshot'
/** Mirrors SNAPSHOT_MAX_CHARS on the server; anything bigger is refused. */
export const SNAPSHOT_MAX_CHARS = 400_000
/** An app with no snapshot script (or one that never goes quiet) still gets
 *  its live frame shown after this long. */
export const SNAPSHOT_MAX_COVER_MS = 25_000

export const snapshotKey = (slug: string) => `appsnap:${slug}`

export type CardSnapshot = { html: string; at: number }

/**
 * The snapshot html carried by `e`, or null when the message is not one we
 * trust: it must come from THIS card's frame window AND from the origin the
 * frame was pointed at. Another app's frame, another tab, or the page itself
 * gets nothing stored.
 */
export function acceptSnapshot(
  e: Pick<MessageEvent, 'data' | 'origin' | 'source'>,
  frameWindow: Window | null | undefined,
  frameUrl: string,
): string | null {
  if (!frameWindow || e.source !== frameWindow) return null
  let origin: string
  try {
    origin = new URL(frameUrl).origin
  } catch {
    return null
  }
  if (e.origin !== origin) return null
  const d = e.data as { type?: unknown; html?: unknown } | null
  if (!d || typeof d !== 'object' || d.type !== SNAPSHOT_TYPE) return null
  if (typeof d.html !== 'string' || !d.html || d.html.length > SNAPSHOT_MAX_CHARS) return null
  return d.html
}
