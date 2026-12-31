// Local zoom of the live browser pane's frame (Avery,
// on iPad: "I can't zoom in on the pane anymore").
//
// The frame <img> is `touch-none` and every one-finger touch goes to the
// remote page, and the app's viewport is user-scalable=no — so the pane
// zooms ITSELF: a CSS `translate(x,y) scale(s)` with origin 0 0. Nothing here
// is ever sent to the remote page.
//
// Coordinates are in the frame's UNTRANSFORMED box (w × h, origin at its
// top-left). A point p on screen shows content point (p - t) / s.

export type Zoom = { s: number; x: number; y: number }

export const ZOOM_MIN = 1
export const ZOOM_MAX = 4
export const ZOOM_STEP = 1.5
export const NO_ZOOM: Zoom = { s: 1, x: 0, y: 0 }

const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v))

/** Keep the scaled frame covering its box: no gap on any side. (`z.s` is
 *  already within ZOOM_MIN..ZOOM_MAX — the callers clamp it.) */
function clampPan(z: Zoom, w: number, h: number): Zoom {
  return { s: z.s, x: clamp(z.x, w - w * z.s, 0), y: clamp(z.y, h - h * z.s, 0) }
}

/** Zoom to scale `s`, keeping the content under (px, py) where it is. */
export function zoomAt(z: Zoom, s: number, px: number, py: number, w: number, h: number): Zoom {
  const s1 = clamp(s, ZOOM_MIN, ZOOM_MAX)
  const cx = (px - z.x) / z.s
  const cy = (py - z.y) / z.s
  return clampPan({ s: s1, x: px - cx * s1, y: py - cy * s1 }, w, h)
}

/**
 * A pinch: started at zoom `z0` with fingers `d0` apart around (p0x, p0y);
 * now `d` apart around (px, py). Scales by d/d0 and pans with the midpoint,
 * so the content that was under the fingers stays under them.
 */
export function pinch(
  z0: Zoom, d0: number, p0x: number, p0y: number,
  d: number, px: number, py: number, w: number, h: number,
): Zoom {
  const s1 = clamp(z0.s * (d0 > 0 ? d / d0 : 1), ZOOM_MIN, ZOOM_MAX)
  const cx = (p0x - z0.x) / z0.s
  const cy = (p0y - z0.y) / z0.s
  return clampPan({ s: s1, x: px - cx * s1, y: py - cy * s1 }, w, h)
}

export function zoomTransform(z: Zoom): string | undefined {
  return z.s > 1 ? `translate(${z.x}px, ${z.y}px) scale(${z.s})` : undefined
}
