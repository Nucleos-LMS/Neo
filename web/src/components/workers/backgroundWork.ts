import { useSyncExternalStore } from 'react'
import type { TaskWorkers } from '../../lib/api'
import { workerStatusMeta } from './model'

/**
 * Background work per task, shared by the header's worker badge (which
 * already polls GET /api/tasks/<n>/workers) and the status pill.
 *
 * User sweep: the thread header said a green "done" while the
 * progress card right under it said "Job alive · running 20s". The pill
 * tracked the TURN; a detached job (or a background pane run) outlives the
 * turn. The badge's own poll publishes the count here, so the pill tells
 * the truth without a second poller.
 */

/** Live workers that are not the turn itself: detach jobs, pane runs. */
export function backgroundWorkCount(data: TaskWorkers | null): number {
  const items = data && Array.isArray(data.items) ? data.items : []
  return items.filter(i => i.kind !== 'turn' && workerStatusMeta(i.status).live).length
}

/** The pill's state: a finished turn with background work still live is
 *  NOT "done". */
export function pillState(
  status: 'pending' | 'done' | 'idle',
  background: number,
): { key: 'pending' | 'done' | 'idle' | 'background'; label: string } {
  if (status !== 'pending' && background > 0) {
    return { key: 'background', label: background === 1 ? 'job running' : `${background} jobs running` }
  }
  return { key: status, label: { pending: 'working', done: 'done', idle: 'idle' }[status] }
}

const counts = new Map<number, number>()
const subs = new Set<() => void>()

export function setBackgroundWork(taskNumber: number, n: number): void {
  if ((counts.get(taskNumber) ?? 0) === n) return
  if (n) counts.set(taskNumber, n)
  else counts.delete(taskNumber)
  subs.forEach(f => f())
}

export function useBackgroundWork(taskNumber: number): number {
  return useSyncExternalStore(
    cb => {
      subs.add(cb)
      return () => subs.delete(cb)
    },
    () => counts.get(taskNumber) ?? 0,
    () => 0,
  )
}
