import { useEffect, useState, useSyncExternalStore } from 'react'

/**
 * WHERE THE WORKER PANEL DOCKS (the owner's standing panel rule:
 * "overlay panels dock and shift the layout on desktop, modal only on
 * phone").
 *
 * The first cut of the Workers panel was `position: fixed` at the right edge,
 * so on desktop it sat ON TOP of the thread and clipped the header's model
 * picker and the message bubbles. Now the app's layout row (PinDockFrame,
 * the same frame that reserves a column for the pin dock and the browser)
 * renders a real in-flow WorkerDockColumn while the panel is open, and the
 * panel portals INTO it. The page column is `flex-1 min-w-0`, so it shrinks
 * and reflows beside the panel instead of being covered.
 *
 * With the browser / pin dock also open: the Workers column sits to the LEFT
 * of the dock's reserved column (lg+), so the thread, Workers and browser
 * are three side-by-side columns. Between 640 and 1023px the browser dock is
 * itself an overlay (that is its existing behaviour), so there it covers the
 * Workers column as it covers the thread; closing the browser shows both.
 *
 * The header button and the frame live in different component trees, so the
 * open state and the slot element travel through this tiny external store.
 */

type State = { task: number | null; slot: HTMLElement | null }
let state: State = { task: null, slot: null }
const listeners = new Set<() => void>()
const emit = () => listeners.forEach(l => l())
const subscribe = (l: () => void) => {
  listeners.add(l)
  return () => listeners.delete(l)
}

/** The header button reports which task's panel is open (null = closed). */
export function setWorkerDockTask(task: number | null) {
  if (state.task === task) return
  state = { ...state, task }
  emit()
}

/** Clear only if THIS task still owns the dock (a newer thread may have it). */
export function releaseWorkerDock(task: number) {
  if (state.task === task) setWorkerDockTask(null)
}

function setSlot(slot: HTMLElement | null) {
  if (state.slot === slot) return
  state = { ...state, slot }
  emit()
}

export function useWorkerDockTask(): number | null {
  return useSyncExternalStore(subscribe, () => state.task, () => null)
}

/** The in-flow column element the panel should portal into, or null. */
export function useWorkerDockSlot(): HTMLElement | null {
  return useSyncExternalStore(subscribe, () => state.slot, () => null)
}

/** Below this width the panel is a modal bottom sheet, never a column. */
export const WORKER_DOCK_MIN_VW = 640

/**
 * The reserved column. Rendered by PinDockFrame between the page and the pin
 * dock's spacer. Renders nothing unless the panel is open for `taskNumber`
 * on a desktop-width viewport.
 */
export function WorkerDockColumn({ taskNumber, vw }: { taskNumber: number | null; vw: number }) {
  const open = useWorkerDockTask()
  const active = taskNumber != null && open === taskNumber && vw >= WORKER_DOCK_MIN_VW
  const [el, setEl] = useState<HTMLElement | null>(null)
  useEffect(() => {
    if (!active || !el) return
    setSlot(el)
    return () => {
      if (state.slot === el) setSlot(null)
    }
  }, [active, el])
  if (!active) return null
  return (
    <div
      ref={setEl}
      data-worker-dock=""
      className="sticky z-30 w-[23rem] max-w-[50vw] shrink-0 self-start"
      style={{ top: 'var(--echo-tabbar-h, 0px)', height: 'calc(100dvh - var(--echo-tabbar-h, 0px))' }}
    />
  )
}
