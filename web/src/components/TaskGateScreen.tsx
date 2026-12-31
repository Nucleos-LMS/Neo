import { useState } from 'react'
import { Link } from 'react-router-dom'
import { CaretLeft, LockSimple, MagnifyingGlass } from '@phosphor-icons/react'
import { AccentButton } from './ui'
import { requestThreadAccess, type ThreadAccessRequest } from '../lib/api'

/** What a thread page shows INSTEAD of the thread when it can't be opened
 *  (Avery opened one and got the full chrome — status pill, model
 *  picker, star, composer — around "Couldn't load this task").
 *
 *  - `no_access`: the thread exists and you are an org member who isn't on
 *    it. ONLY its title, a lock, and Request access (which asks the owner).
 *  - `not_found`: no such thread (or nothing you may know exists).
 *
 *  Deliberately no mascot avatar and no thread chrome of any kind. */
export type TaskGate =
  | { kind: 'no_access'; title: string; request: ThreadAccessRequest | null }
  | { kind: 'not_found' }

export function TaskGateScreen({
  gate, taskNumber, embedded = false,
}: { gate: TaskGate; taskNumber: string | number; embedded?: boolean }) {
  return (
    <div className="relative flex min-h-full flex-1 flex-col bg-canvas" data-task-gate={gate.kind}>
      {!embedded && (
        <Link
          to="/tasks"
          aria-label="Back to tasks"
          className="absolute left-2 top-3 rounded-pill p-1.5 text-ink-soft hover:bg-bubble focus:outline-none focus-visible:ring-2 focus-visible:ring-blue sm:left-3"
        >
          <CaretLeft size={18} weight="bold" />
        </Link>
      )}
      <div className="mx-auto flex max-w-[30rem] flex-1 flex-col items-center justify-center gap-3 px-6 py-24 text-center">
        {gate.kind === 'no_access'
          ? <NoAccess gate={gate} taskNumber={taskNumber} />
          : <NotFound />}
      </div>
    </div>
  )
}

function NotFound() {
  return (
    <>
      <MagnifyingGlass size={36} weight="regular" className="text-ink-muted" aria-hidden />
      <p className="text-[17px] font-medium text-ink">Thread not found</p>
      <p className="text-[14px] text-ink-soft">
        This thread doesn't exist. It may have been deleted, or the link is wrong.
      </p>
      <Link
        to="/tasks"
        className="mt-1 rounded-pill bg-ink px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-canvas hover:brightness-110"
      >
        Back to tasks
      </Link>
    </>
  )
}

function NoAccess({
  gate, taskNumber,
}: { gate: Extract<TaskGate, { kind: 'no_access' }>; taskNumber: string | number }) {
  const initialPending = gate.request?.status === 'pending' ? gate.request.owner_name : ''
  const [sentTo, setSentTo] = useState<string>(initialPending)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const declinedBy = !sentTo && gate.request?.status === 'denied' ? gate.request.owner_name : ''

  const ask = async () => {
    if (busy || sentTo) return
    setBusy(true)
    setErr('')
    try {
      const r = await requestThreadAccess(taskNumber)
      if (r.already) {
        // Access arrived in the meantime: just open it.
        window.location.reload()
        return
      }
      setSentTo(r.owner_name || r.owner || 'the owner')
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Couldn't send the request. Try again.")
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <LockSimple size={36} weight="regular" className="text-ink-muted" aria-hidden />
      <p className="text-[17px] font-medium text-ink">You don't have access to this thread</p>
      {gate.title ? (
        <p className="max-w-full break-words text-[15px] text-ink-soft" data-gate-title="">
          {gate.title}
        </p>
      ) : null}
      <AccentButton
        accent="blue"
        size="md"
        onClick={ask}
        disabled={busy || !!sentTo}
        className="mt-2 disabled:cursor-default disabled:opacity-60"
        data-request-access=""
      >
        {sentTo ? 'Request sent' : busy ? 'Requesting…' : declinedBy ? 'Request again' : 'Request access'}
      </AccentButton>
      {sentTo ? (
        <p className="text-[13px] text-ink-soft" role="status">Request sent to {sentTo}</p>
      ) : declinedBy ? (
        <p className="text-[13px] text-ink-soft" role="status">{declinedBy} declined your last request.</p>
      ) : null}
      {err ? <p className="text-[13px] text-red" role="alert">{err}</p> : null}
    </>
  )
}
