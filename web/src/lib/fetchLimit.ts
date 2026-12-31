/**
 * A page-wide cap on concurrent GETs.
 *
 * Opening one big thread fired ~510 API requests in 20 s: every
 * progress card's feed + liveness and every #NNNN jump card went out at once.
 * The server runs those on a ~40-thread pool, so one tab opening one thread
 * queued every other user behind it. The queue now lives HERE, in the tab
 * that caused it: at most GET_MAX_IN_FLIGHT GETs run at once, the rest wait
 * their turn (FIFO). Writes (POST/PUT/PATCH/DELETE) are never queued: a user
 * action must not wait behind background reads. Long-polls and streams are
 * exempt too: they hold a slot for their whole life by design.
 */

export const GET_MAX_IN_FLIGHT = 8

/** THREAD FREEZE: no GET may hold a slot forever.
 *  iOS suspends a WKWebView mid-request when the app is backgrounded and the
 *  request can come back neither answered nor failed; with no timeout it
 *  kept its slot (and the thread's one-at-a-time poller) until the app was
 *  restarted. A queued GET past this long is abandoned as a network error. */
export const GET_TIMEOUT_MS = 20_000

/** Thrown when OUR timeout (not the caller's signal) ends a GET: a plain
 *  TypeError, so `request()` reports it as "can't reach Neo", never as a
 *  caller-initiated abort that callers silently swallow. */
export class FetchTimeout extends TypeError {
  constructor() {
    super('Request timed out')
    this.name = 'FetchTimeout'
  }
}

/** Requests that hold the connection open on purpose (long-poll / stream). */
const EXEMPT = [
  /\/vm\/frame\b/,
  /\/tts\/stream\b/,
  /\/stream(\b|\/|\?)/,
  /\/events(\b|\/|\?)/,
  /[?&](wait|hold|after_wait)=/,
]

let active = 0
const waiting: Array<() => void> = []

/** Test seams. */
export function getsInFlight(): number {
  return active
}
export function getsQueued(): number {
  return waiting.length
}

function urlOf(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input
  if (input instanceof URL) return input.href
  return (input as Request).url
}

export function isLimited(input: RequestInfo | URL, init?: RequestInit & { unlimited?: boolean }): boolean {
  if (init?.unlimited) return false
  const method = (init?.method || (typeof input === 'object' && 'method' in input ? (input as Request).method : '') || 'GET').toUpperCase()
  if (method !== 'GET' && method !== 'HEAD') return false
  const url = urlOf(input)
  return !EXEMPT.some(re => re.test(url))
}

function release(): void {
  active = Math.max(0, active - 1)
  const next = waiting.shift()
  if (next) next()
}

/** Wait for a slot; rejects with AbortError if `signal` aborts while queued. */
function acquire(signal?: AbortSignal | null): Promise<void> {
  if (active < GET_MAX_IN_FLIGHT && waiting.length === 0) {
    active++
    return Promise.resolve()
  }
  return new Promise<void>((resolve, reject) => {
    const go = () => {
      signal?.removeEventListener('abort', onAbort)
      active++
      resolve()
    }
    const onAbort = () => {
      const i = waiting.indexOf(go)
      if (i >= 0) waiting.splice(i, 1)
      reject(signal?.reason instanceof Error ? signal.reason : new DOMException('Aborted', 'AbortError'))
    }
    if (signal?.aborted) {
      onAbort()
      return
    }
    signal?.addEventListener('abort', onAbort, { once: true })
    waiting.push(go)
  })
}

/**
 * `fetch`, but a GET waits for one of GET_MAX_IN_FLIGHT page-wide slots.
 * The slot is held until the RESPONSE HEADERS arrive (the body read is cheap
 * and the server's thread is already free by then). Pass `unlimited: true`
 * for a call that must never queue.
 */
export async function limitedFetch(
  input: RequestInfo | URL,
  init?: RequestInit & { unlimited?: boolean; timeoutMs?: number },
): Promise<Response> {
  const { unlimited: _u, timeoutMs, ...rest } = init ?? {}
  void _u
  const limited = isLimited(input, init)
  // Every limited GET gets the timeout; an unlimited call opts in with
  // `timeoutMs` (the thread's since-poll). Long-polls and streams never do.
  const ms = timeoutMs ?? (limited ? GET_TIMEOUT_MS : 0)
  if (!limited) return ms > 0 ? timedFetch(input, rest, ms) : fetch(input, rest)
  await acquire(rest.signal)
  try {
    return await timedFetch(input, rest, ms)
  } finally {
    release()
  }
}

/** `fetch` that rejects with FetchTimeout after `ms` (0 = never), aborting
 *  the request; the caller's own signal still aborts it as before. */
async function timedFetch(input: RequestInfo | URL, init: RequestInit, ms: number): Promise<Response> {
  if (!(ms > 0)) return fetch(input, init)
  const ctl = new AbortController()
  const outer = init.signal
  let timedOut = false
  const onOuter = () => ctl.abort(outer?.reason)
  if (outer?.aborted) ctl.abort(outer.reason)
  else outer?.addEventListener('abort', onOuter, { once: true })
  const t = setTimeout(() => {
    timedOut = true
    ctl.abort()
  }, ms)
  try {
    return await fetch(input, { ...init, signal: ctl.signal })
  } catch (e) {
    if (timedOut) throw new FetchTimeout()
    throw e
  } finally {
    clearTimeout(t)
    outer?.removeEventListener('abort', onOuter)
  }
}
