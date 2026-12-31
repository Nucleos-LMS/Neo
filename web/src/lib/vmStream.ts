// Is the home VM viewer's picture LIVE? (Avery:
// "VM frozen again?", twice, while the VM answered every server-side click.)
//
// The viewer long-polls /vm/frame. Before this, three things could leave the
// last image up forever with no sign at all: a request that never settles
// (a dead connection after the Mac slept or the network changed: fetch has
// no timeout of its own), a server that keeps answering 204 because its
// frame thread is stuck, and an `after=` from before a VM/server restart.
// The rule now: the age of the newest frame decides, whatever the transport
// says. Older than VM_STALE_MS → "Reconnecting…" and a fresh connection from
// seq 0; older than VM_LOST_MS → "Connection lost" with a Reconnect button
// (it keeps retrying by itself too).

/** One frame long-poll may take this long (the server holds it 2.5s). */
export const VM_FRAME_TIMEOUT_MS = 10_000
/** No new frame for this long: the picture is stale; reconnect. */
export const VM_STALE_MS = 8_000
/** No new frame for this long: say the connection is lost. */
export const VM_LOST_MS = 25_000
/** One input may take this long before the queue moves on (it says so). */
export const VM_INPUT_TIMEOUT_MS = 45_000

export type VmStreamState = 'connecting' | 'live' | 'stale' | 'lost'

/** The viewer's state from the newest frame's age. `lastFrameAt` 0 = none
 *  since this connection began at `since`. */
export function vmStreamState(lastFrameAt: number, since: number, now: number): VmStreamState {
  if (!lastFrameAt) {
    const waited = now - since
    if (waited >= VM_LOST_MS) return 'lost'
    if (waited >= VM_STALE_MS) return 'stale'
    return 'connecting'
  }
  const age = now - lastFrameAt
  if (age >= VM_LOST_MS) return 'lost'
  if (age >= VM_STALE_MS) return 'stale'
  return 'live'
}

/** `fetch` that gives up after `ms` (or when `outer` aborts). */
export async function fetchWithin(
  url: string,
  init: RequestInit,
  ms: number,
  outer?: AbortSignal,
): Promise<Response> {
  const ctl = new AbortController()
  const stop = () => ctl.abort()
  if (outer?.aborted) ctl.abort()
  outer?.addEventListener('abort', stop, { once: true })
  const t = setTimeout(stop, ms)
  try {
    return await fetch(url, { ...init, signal: ctl.signal })
  } finally {
    clearTimeout(t)
    outer?.removeEventListener('abort', stop)
  }
}
