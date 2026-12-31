/**
 * Which thread a tap on a list row means, when the list may have reordered
 * under the finger.
 *
 * The list applies a fresh order only in a pointer-quiet window, so a reorder
 * can still paint between the moment you aim and the moment you touch. The
 * old rule re-mapped every tap within a fixed 800 ms of a swap to the thread
 * that row USED to show — and that is the bug the owner hit on the iPad:
 * come back to the list, the refetch reorders it ~0.7 s later
 * (the thread you were just in jumps to the top), you tap a row you can
 * plainly see, and the 800 ms rule sends you to its previous occupant. The
 * window was a guess at eye-to-tap latency; it cannot tell "I aimed before the
 * swap" from "I read the new order and tapped".
 *
 * The fact that can tell them apart is WHEN THE FINGER WENT DOWN. A touch that
 * started before the swap painted meant the old row; a touch that started
 * after it meant what was on screen. No window, no guess.
 */
/**
 * A drawn frame is not instantly seen: pixels reach the glass a frame or two
 * after the frame starts, and nobody re-aims a finger in under ~150 ms. A
 * touch that lands this soon after the new rows were drawn was aimed at the
 * old ones. Measured from the real paint (lib/paintedOrder.ts), not from when
 * the reorder was scheduled; kept far below the 800 ms window that misfired.
 */
export const SEEN_MS = 150

export type AppliedSwap = {
  /** task numbers by row position, as painted just before the swap */
  prev: number[]
  /** when the new order painted (ms, same clock as `downAt`) */
  at: number
}

export function resolveTap(args: {
  /** the task the row shows now */
  taskNumber: number
  /** the row's position in the list */
  index: number
  /** when the pointer went down for this tap (ms); undefined = unknown */
  downAt?: number
  /** the most recent reorder, if any */
  swap: AppliedSwap | null
}): number {
  const { taskNumber, index, downAt, swap } = args
  if (!swap || downAt == null) return taskNumber
  if (downAt >= swap.at + SEEN_MS) return taskNumber // you saw the new order; tap means it
  const seen = swap.prev[index]
  return seen != null ? seen : taskNumber // landed before the new rows were seen: the old row
}
