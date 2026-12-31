import { useSyncExternalStore } from 'react'

/** Spend formatting for the per-task cost badge.
 *
 *  Thread costs span four orders of magnitude — a one-line reply is a tenth
 *  of a cent, a week of sweeps is hundreds of dollars — so a fixed precision
 *  is wrong at one end or the other. Rules:
 *    >= $10   no cents  ($100)
 *    >= $1    cents     ($4.31)
 *    >= $0.01 cents     ($0.42)
 *    > 0      "<$0.01"  (never "$0.00", which reads as free)
 */
export function fmtUSD(usd: number | null | undefined): string {
  const n = typeof usd === 'number' && isFinite(usd) ? usd : 0
  if (n <= 0) return ''
  if (n < 0.01) return '<$0.01'
  if (n < 10) return `$${n.toFixed(2)}`
  return `$${Math.round(n).toLocaleString()}`
}

/* ------------------------- Show-the-cost preference ------------------------ *
 *
 * The spend badge is OPT-IN. The real value lives in user
 * settings (`show_thread_cost`, default false) so it follows the person across
 * devices; this module mirrors it into localStorage for the same reason
 * homepage.ts does — the task list and the thread header paint before
 * /api/settings has answered, and a badge that flashes in and then vanishes is
 * worse than one that never appeared. Worst case after flipping it on another
 * device: one load without it, every load after that is right.
 */

const SHOW_COST_KEY = 'echo.showThreadCost.v1'

/** Everyone rendering a badge subscribes, so flipping the Settings toggle
 *  updates the open task list behind it instead of waiting for a remount. */
const costListeners = new Set<() => void>()

export function showThreadCost(): boolean {
  try {
    return localStorage.getItem(SHOW_COST_KEY) === '1'
  } catch {
    return false
  }
}

export function cacheShowThreadCost(on: boolean | null | undefined): void {
  const next = !!on
  if (next === showThreadCost()) return
  try {
    localStorage.setItem(SHOW_COST_KEY, next ? '1' : '0')
  } catch {
    /* private mode / blocked storage — the badge just stays at its default */
  }
  costListeners.forEach(fn => fn())
}

function subscribeShowThreadCost(fn: () => void): () => void {
  costListeners.add(fn)
  return () => {
    costListeners.delete(fn)
  }
}

/** Does this viewer want thread spend on screen? Live — re-renders on change. */
export function useShowThreadCost(): boolean {
  return useSyncExternalStore(subscribeShowThreadCost, showThreadCost, () => false)
}
