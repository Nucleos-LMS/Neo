/**
 * Blur whatever has focus inside `root`, while `root` is still in the
 * document.
 *
 * The browser pane keeps its hidden typing field focused on purpose: every
 * pane control preventDefaults its pointerdown so the phone keyboard stays
 * up. So when the dock closes (or the pane unmounts) the field is REMOVED
 * while it still has focus. Removal fires no blur, and iOS never ends the
 * editing session it opened for that field: its text loupe stays armed and
 * claims the next long-press anywhere on the page with a touchcancel. That is
 * why long-pressing a thread link stopped working after the pane had been
 * used ("long press on links stops working at all"). Blurring first ends the
 * session the normal way.
 *
 * Call it from a useLayoutEffect CLEANUP: React runs those before it removes
 * the host nodes, so `root` is still connected and blur() takes effect.
 */
export function releaseFocusWithin(root: Element | null | undefined): void {
  if (!root || typeof document === 'undefined') return
  const active = document.activeElement
  if (active instanceof HTMLElement && active !== document.body && root.contains(active)) active.blur()
}
