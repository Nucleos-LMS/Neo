import { useState } from 'react'
import { Stop } from '@phosphor-icons/react'
import { ApiError, stopTaskWorker } from '../../lib/api'
import type { TaskWorkerItem } from '../../lib/api'
import { workerStatusMeta } from './model'

/** Whether the panel offers Stop for this worker. Pane runs only when the
 *  server says so (it re-checks the run is THIS viewer's, on THIS task, by
 *  run id, before cancelling). */
export function canStopWorker(w: TaskWorkerItem): boolean {
  const live = workerStatusMeta(w.status).live
  return live && (w.kind === 'pane' ? w.stoppable === true : w.stoppable !== false && (w.kind === 'job' || w.kind === 'turn'))
}

/** The scoped Stop: a button, then an inline confirm. Shared by
 *  the tile and the detail view. */
export function WorkerStop({
  w, taskNumber, onChanged, className,
}: {
  w: TaskWorkerItem
  taskNumber: number
  onChanged?: () => void
  className?: string
}) {
  const [confirming, setConfirming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  if (!canStopWorker(w)) return null

  const stop = async () => {
    setBusy(true)
    setErr(null)
    try {
      const r = await stopTaskWorker(taskNumber, w.id)
      if (r && r.ok === false) setErr(r.error || 'Stop refused')
      setConfirming(false)
      onChanged?.()
    } catch (e) {
      const code = e instanceof ApiError ? (e.code || e.message) : 'Could not stop'
      setErr(code === 'not_running' || code === 'not_found' ? 'Already stopped' : code === 'pid_not_this_job' ? 'Refused: pid no longer belongs to this job' : String(code))
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      {!confirming && (
        <button
          type="button"
          onClick={() => setConfirming(true)}
          className={className ?? 'ml-auto inline-flex items-center gap-1 rounded-pill border border-line px-2 py-0.5 text-[11px] font-medium text-ink-soft hover:border-red hover:text-red'}
          data-testid="worker-stop"
        >
          <Stop size={10} weight="fill" /> Stop
        </button>
      )}
      {confirming && (
        <span className="mt-2 flex w-full basis-full items-center gap-2 rounded-card bg-bubble px-2 py-1.5 text-[12px]" role="group" aria-label="Confirm stop">
          <span className="text-ink-soft">{w.kind === 'turn' ? 'Stop this task’s current turn?' : w.kind === 'pane' ? 'Stop this browser run?' : 'Stop this job?'}</span>
          <button
            type="button"
            disabled={busy}
            onClick={stop}
            className="ml-auto rounded-pill bg-red px-2 py-0.5 font-semibold text-on-red disabled:opacity-60"
            data-testid="worker-stop-confirm"
          >
            {busy ? 'Stopping…' : 'Stop'}
          </button>
          <button type="button" onClick={() => setConfirming(false)} className="rounded-pill px-2 py-0.5 text-ink-soft hover:text-ink">
            Cancel
          </button>
        </span>
      )}
      {err && <span className="mt-1 basis-full text-[11px] text-red" role="alert">{err}</span>}
    </>
  )
}
