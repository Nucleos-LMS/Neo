import { useEffect, useState } from 'react'
import { Navigate } from 'react-router-dom'
import { labsBotsEnabled } from './labs'

/* Route guard for /bots/**. Fails closed: until /api/labs says
 * labs_bots === true nothing renders, and a no (or any error) goes Home. */
export function LabsGate({ children }: { children: React.ReactNode }) {
  const [on, setOn] = useState<boolean | null>(null)
  useEffect(() => {
    let alive = true
    labsBotsEnabled().then(v => { if (alive) setOn(v) })
    return () => { alive = false }
  }, [])
  if (on === null) return null
  return on ? <>{children}</> : <Navigate to="/" replace />
}
