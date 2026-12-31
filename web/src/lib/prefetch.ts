import { getTask } from './api'
import { setCached } from './swr'

/**
 * Warm the task-detail SWR cache for a background tab, so switching to it
 * renders instantly from cache (TaskChatPage seeds from `task:{n}` and then
 * revalidates under the rainbow rule).
 *
 * The cached value MUST mirror TaskChatPage's CachedDetail shape, and it is a
 * TAIL, fetched exactly like the page's own open (`?tail=PREFETCH_TAIL`): the
 * page then renders the same rows from cache as from the network, and
 * `has_more_before` rides along so its scroll-back fetch still offers the
 * older pages.
 *
 * This used to load every open tab's WHOLE thread, all
 * at once. A big thread is 2-4 s of server CPU and up to 2.4 MB, and since the
 * server's handlers share one GIL, a 4-tab wake stretched every other request
 * to 1-3 s. Now: tail only, ONE prefetch in flight page-wide, the rest queued
 * and spaced PREFETCH_GAP_MS apart.
 */

/** Same as TaskChatPage's TAIL_N. */
export const PREFETCH_TAIL = 60
/** Pause between two queued prefetches, so a wake is a trickle not a herd. */
export const PREFETCH_GAP_MS = 400

type Poll = { status: string; unread?: boolean }
type Stamp = { at: number; status: string; unread: boolean }
const last = new Map<string, Stamp>()
// Queued task -> the newest poll seen for it (re-asking just refreshes it).
const queue = new Map<string, Poll>()
let running: string | null = null
let timer: ReturnType<typeof setTimeout> | null = null

// Re-warm when the shared tab poll sees movement, or every 90s regardless —
// long enough that idle tabs cost almost nothing, short enough that a
// switched-to tab is rarely staler than the poll itself.
const STALE_MS = 90_000

export function prefetchTaskDetail(taskNumber: string, poll: Poll): void {
  const prev = last.get(taskNumber)
  const changed =
    !prev || prev.status !== poll.status || prev.unread !== !!poll.unread
  if (!changed && prev && Date.now() - prev.at < STALE_MS) return
  if (running === taskNumber) return
  queue.set(taskNumber, poll)
  if (running === null && timer === null) pump()
}

function pump(): void {
  timer = null
  if (running !== null) return
  const next = queue.entries().next()
  if (next.done) return
  const [taskNumber, poll] = next.value
  queue.delete(taskNumber)
  running = taskNumber
  getTask(taskNumber, undefined, PREFETCH_TAIL)
    .then(detail => {
      setCached(`task:${taskNumber}`, {
        task: detail.task,
        messages: detail.messages ?? [],
        last_id: detail.last_id,
        is_live: !!detail.is_live,
        has_more_before: !!detail.has_more_before,
      })
      last.set(taskNumber, {
        at: Date.now(),
        status: poll.status,
        unread: !!poll.unread,
      })
    })
    .catch(() => {})
    .finally(() => {
      running = null
      if (queue.size) timer = setTimeout(pump, PREFETCH_GAP_MS)
    })
}

/** Test hook: forget every stamp, queued item and in-flight marker. */
export function _resetPrefetchForTest(): void {
  last.clear()
  queue.clear()
  running = null
  if (timer !== null) clearTimeout(timer)
  timer = null
}
