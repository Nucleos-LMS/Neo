/**
 * The task numbers this page has already seen in a task list.
 *
 * A thread that says "#6105" (a run id, a ticket number) used to make the
 * jump card fetch /api/tasks/6105/card — a guaranteed 404. One long task fired 85
 * of those per open, 64 of them 404s. Any number well above the highest task
 * this viewer has been shown cannot be a task they can open, so it is never
 * fetched. KNOWN_TASK_SLACK leaves room for tasks created since the list
 * loaded (a thread that just spun one up still gets its card).
 */

export const KNOWN_TASK_SLACK = 25

let maxSeen = 0
const seen = new Set<number>()

export function noteTasks(nums: Iterable<number | string | null | undefined>): void {
  for (const raw of nums) {
    const n = Number(raw)
    if (!Number.isFinite(n) || n <= 0) continue
    seen.add(n)
    if (n > maxSeen) maxSeen = n
  }
}

/** Highest task number seen this page load (0 = no list seen yet). */
export function maxKnownTask(): number {
  return maxSeen
}

export function isKnownTask(n: number): boolean {
  return seen.has(n)
}

/** False only when `n` cannot be a task this viewer can open: a list has been
 *  seen and `n` sits beyond its highest number plus the slack. Unknown (no
 *  list yet) is never a reason to refuse. */
export function couldBeTask(n: number): boolean {
  if (!Number.isFinite(n) || n <= 0) return false
  if (seen.has(n)) return true
  if (maxSeen === 0) return true
  return n <= maxSeen + KNOWN_TASK_SLACK
}

/** Test seam. */
export function resetKnownTasks(): void {
  maxSeen = 0
  seen.clear()
}
