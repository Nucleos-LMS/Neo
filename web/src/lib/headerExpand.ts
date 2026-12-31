import { useCallback, useEffect, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'

/**
 * Expand-then-act for the popped-open task sheet (Avery,
 * iPhone: "Workers view, Browser view do nothing in the popup").
 *
 * The sheet (TaskPanel) hosts <TaskChatPage embedded/> at z-[60]. Three header
 * controls open something that lives OUTSIDE that sheet and paints under it:
 *  - browser → the PinDock frame's browser pane (App level, z-40/50),
 *  - workers → WorkerPanel (fixed z-50, or the layout's WorkerDock column),
 *  - pins    → the PinDock frame (App level).
 * So in the sheet a tap "did nothing" — it worked, behind the sheet.
 *
 * Instead of each one learning a second, sheet-sized home, a tap in the sheet
 * EXPANDS to /tasks/N?open=<action> and the full page runs the very same
 * handler once (and strips the param, so Back/reload does not re-fire it).
 * Controls that work inline (model picker, hands-free headset, autopilot
 * wheel, star — all portalled at z-[100] or global) are left alone.
 */
export const HEADER_ACTIONS = ['browser', 'workers', 'pins'] as const
export type HeaderAction = (typeof HEADER_ACTIONS)[number]

export const OPEN_PARAM = 'open'

export function parseHeaderAction(v: string | null | undefined): HeaderAction | null {
  return v && (HEADER_ACTIONS as readonly string[]).includes(v) ? (v as HeaderAction) : null
}

export function expandUrl(taskNumber: number | string, action: HeaderAction): string {
  return `/tasks/${taskNumber}?${OPEN_PARAM}=${action}`
}

/** Header wiring shared by TaskHeader and its buttons. `expand` is set ONLY in
 *  the embedded sheet; `autoRun` names the one action the full page should
 *  run on arrival, and `onAutoRan` clears it so it runs exactly once. */
export type HeaderExpandProps = {
  expand?: (action: HeaderAction) => void
  autoRun?: HeaderAction | null
  onAutoRan?: () => void
}

/** The full page's half: read ?open=<action> once, strip it from the URL
 *  (replace, so Back/reload never re-fires it) and only THEN hand the action
 *  out — on the render after the strip, so a dock that pushes its own history
 *  entry when it opens is never replaced by the strip. Returns [action,
 *  clear]. Embedded: always null (the sheet never consumes it). */
export function useHeaderAutoRun(embedded: boolean): [HeaderAction | null, () => void] {
  const location = useLocation()
  const navigate = useNavigate()
  const [autoRun, setAutoRun] = useState<HeaderAction | null>(null)
  useEffect(() => {
    if (embedded) return
    const sp = new URLSearchParams(location.search)
    if (!sp.has(OPEN_PARAM)) return
    const next = parseHeaderAction(sp.get(OPEN_PARAM))
    sp.delete(OPEN_PARAM)
    const q = sp.toString()
    navigate(
      { pathname: location.pathname, search: q ? `?${q}` : '', hash: location.hash },
      { replace: true, state: location.state },
    )
    if (next) setAutoRun(next)
  }, [embedded, location.search, location.pathname, location.hash, location.state, navigate])
  const clear = useCallback(() => setAutoRun(null), [])
  return [autoRun, clear]
}
