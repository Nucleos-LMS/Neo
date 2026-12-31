/**
 * Widget app cards size to fit their content, so a card is never
 * slightly too tall for its container.
 *
 * The card is the app's page on its OWN origin, so Home can't measure it.
 * The script the server injects into every app HTML page (neo/web/routes/
 * app_ui.py `_SNAPSHOT_JS`) posts `{type: 'neo:card-height', h, vh}` to Neo's
 * origin: h = the page's content height, vh = the frame's own viewport
 * height. Home accepts it only from THIS card's frame window on the origin the
 * frame was pointed at, clamps it, and sets the frame's height. No message
 * (an app served before the script, a blocked script) = the fixed default.
 */

export const HEIGHT_TYPE = 'neo:card-height'
/** The fixed height every widget card had before it could fit (22rem). */
export const DEFAULT_CARD_PX = 352
export const MIN_CARD_PX = 128
export const MAX_CARD_PX = 1200

export const heightKey = (slug: string) => `appheight:${slug}`

export type HeightReport = { h: number; vh: number }

/**
 * The height report carried by `e`, or null when the message is not one we
 * trust: it must come from THIS card's frame window AND from the origin the
 * frame was pointed at, and carry finite, positive numbers.
 */
export function acceptHeight(
  e: Pick<MessageEvent, 'data' | 'origin' | 'source'>,
  frameWindow: Window | null | undefined,
  frameUrl: string,
): HeightReport | null {
  if (!frameWindow || e.source !== frameWindow) return null
  let origin: string
  try {
    origin = new URL(frameUrl).origin
  } catch {
    return null
  }
  if (e.origin !== origin) return null
  const d = e.data as { type?: unknown; h?: unknown; vh?: unknown } | null
  if (!d || typeof d !== 'object' || d.type !== HEIGHT_TYPE) return null
  const h = d.h
  if (typeof h !== 'number' || !Number.isFinite(h) || h <= 0) return null
  const vh = typeof d.vh === 'number' && Number.isFinite(d.vh) && d.vh > 0 ? d.vh : 0
  return { h, vh }
}

export function clampCardHeight(h: number): number {
  return Math.min(MAX_CARD_PX, Math.max(MIN_CARD_PX, Math.round(h)))
}

/**
 * The card's fit state. `h` null = the fixed default. `over` = how far the
 * last report overflowed its viewport.
 */
export type CardFit = { h: number | null; over: number; frozen: boolean }

export const initialFit = (h: number | null = null): CardFit => ({ h, over: 0, frozen: false })

/**
 * Fold one height report into the fit.
 *
 * The loop guard: a page whose height is tied to its own viewport (100vh plus
 * a margin, say) reports "too tall by N" again after every grow, by the same
 * N, and would ratchet up to the max. Two consecutive overflows by the same
 * amount is that page: it keeps the default height, for good. A page that
 * simply fills 100vh reports exactly its viewport and stays where it is.
 */
export function applyHeight(fit: CardFit, r: HeightReport): CardFit {
  if (fit.frozen) return fit
  const over = r.vh > 0 ? r.h - r.vh : 0
  if (over > 1 && fit.over > 1 && Math.abs(over - fit.over) <= 1) {
    return { h: null, over, frozen: true }
  }
  return { h: clampCardHeight(r.h), over, frozen: false }
}
