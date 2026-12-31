import { useCallback, useRef } from 'react'
import { startCall, endCall, recordCallTurn, reportCallReply } from '../lib/api'

/**
 * Binds a hands-free session to a CALL on the server.
 *
 * One hands-free session is one call. The hook owns nothing the conversation
 * depends on: if every request in here failed, the thread would still be a
 * perfectly normal thread with a perfectly normal transcript — you would just
 * lose the envelope and the latency samples. That is deliberate. A transport
 * records that a conversation happened by voice; it is never load-bearing for
 * the conversation itself, which is why every call below swallows its errors
 * instead of surfacing them into a live conversation the user is having.
 *
 * See neo/web/routes/calls.py for the other half.
 */
export function useCallSession(taskNumber: number | string | undefined) {
  const callIdRef = useRef<string | null>(null)
  // The turn awaiting its reply-latency report. Only ever the most recent one:
  // if you speak again before Neo answers, the earlier turn's wait is no
  // longer a clean measurement of anything, so it is dropped rather than
  // mis-attributed.
  const pendingTurnRef = useRef<number | null>(null)

  const onSessionStart = useCallback(() => {
    if (!taskNumber || callIdRef.current) return
    void startCall(Number(taskNumber))
      .then(c => { callIdRef.current = c.call_id })
      .catch(() => { callIdRef.current = null })
  }, [taskNumber])

  const onSessionEnd = useCallback(() => {
    const id = callIdRef.current
    callIdRef.current = null
    pendingTurnRef.current = null
    if (id) void endCall(id).catch(() => {})
  }, [])

  /** Mark a just-sent message as a spoken turn on the live call. */
  const noteTurn = useCallback((messageId: number, asrMs?: number) => {
    const id = callIdRef.current
    if (!id) return
    void recordCallTurn(id, messageId, { asrMs })
      .then(r => { pendingTurnRef.current = r.turn_id })
      .catch(() => {})
  }, [])

  const onReplyHeard = useCallback((ms: number) => {
    const id = callIdRef.current
    const turn = pendingTurnRef.current
    pendingTurnRef.current = null
    if (id && turn != null) reportCallReply(id, turn, ms)
  }, [])

  return { onSessionStart, onSessionEnd, onReplyHeard, noteTurn }
}
