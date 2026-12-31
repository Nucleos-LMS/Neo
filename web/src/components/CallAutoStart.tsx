import { useEffect, useRef } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { useHandsFree } from '../lib/handsFree'

/**
 * Starts the hands-free session on arrival when the thread was opened BY a
 * call ("call Neo" from the home screen navigates here with `startCall` in
 * its route state).
 *
 * Lives inside HandsFreeProvider because that is where the session context is,
 * and it is a component rather than an effect in the page for the same reason.
 *
 * The route state is cleared on the way in, so a refresh doesn't silently
 * reopen the mic on a thread the user is only reading. Starting listen-first
 * (not read-first) is the right default for a call: a thread you just created
 * has no backlog to read, and on an existing one you called to SAY something.
 */
export function CallAutoStart() {
  const hf = useHandsFree()
  const location = useLocation()
  const navigate = useNavigate()
  const firedRef = useRef(false)

  useEffect(() => {
    const wants = (location.state as { startCall?: boolean } | null)?.startCall
    if (!wants || firedRef.current || !hf) return
    firedRef.current = true
    navigate(location.pathname, { replace: true, state: null })
    hf.startListening()
  }, [location, navigate, hf])

  return null
}
