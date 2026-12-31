import { useEffect, useRef } from 'react'
import type { DraftMeta } from './api'

/** The card as this browser displays it: the served meta plus what the person
 *  changed on the card since (`undefined` removes a field). Send and Schedule
 *  return it, and the server refuses when the card has become something else. */
export function asShown(
  meta: DraftMeta | undefined,
  changed: Record<string, unknown> = {},
): Record<string, unknown> {
  const out: Record<string, unknown> = { ...((meta ?? {}) as Record<string, unknown>), ...changed }
  for (const k of Object.keys(out)) if (out[k] === undefined) delete out[k]
  return out
}

/** Run `follow` when the served card itself changed (`served` is its value as
 *  text), never on mount. Without it a card keeps its first text on screen
 *  after a reload brought a newer one. */
export function useServedChange(served: string, follow: () => void): void {
  const last = useRef(served)
  const run = useRef(follow)
  useEffect(() => { run.current = follow })
  useEffect(() => {
    if (last.current === served) return
    last.current = served
    run.current()
  }, [served])
}
