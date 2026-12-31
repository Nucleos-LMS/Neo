/**
 * The browser dock's size (the owner: "make it so I can
 * drag and expand the size of the browser or make it full screen").
 *
 * Two controls, both purely client-side (the remote page keeps its own
 * viewport; the frame just scales):
 *  - a drag handle on the dock's left edge sets its width, remembered per
 *    device;
 *  - a full-screen toggle in the pane's toolbar covers the whole window and
 *    fits the live frame to it.
 */

export const PANE_WIDTH_KEY = 'echo.paneWidth'
export const PANE_MIN_W = 320
/** On a docked (lg+) layout, keep this much of the thread visible. */
export const THREAD_MIN_W = 280

/** Clamp a requested dock width to what this window can hold. Docked beside
 *  the thread (lg+), leave the thread a usable column; as an overlay the dock
 *  may take the whole width. */
export function clampPaneWidth(w: number, viewport: number, overlay: boolean): number {
  const max = overlay ? viewport : Math.max(PANE_MIN_W, viewport - THREAD_MIN_W)
  const min = Math.min(PANE_MIN_W, viewport)
  if (!Number.isFinite(w)) return max
  return Math.round(Math.min(max, Math.max(min, w)))
}

/** Width for a pointer at clientX dragging the LEFT edge of a right-anchored dock. */
export function widthFromPointer(clientX: number, viewport: number, overlay: boolean): number {
  return clampPaneWidth(viewport - clientX, viewport, overlay)
}

export function readPaneWidth(): number | null {
  try {
    const n = Number(localStorage.getItem(PANE_WIDTH_KEY))
    return Number.isFinite(n) && n >= PANE_MIN_W ? n : null
  } catch {
    return null
  }
}

export function writePaneWidth(w: number | null): void {
  try {
    if (w == null) localStorage.removeItem(PANE_WIDTH_KEY)
    else localStorage.setItem(PANE_WIDTH_KEY, String(Math.round(w)))
  } catch {
    /* private mode: the width just isn't remembered */
  }
}
