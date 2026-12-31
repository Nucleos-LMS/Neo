import { ApiError } from './api'

/**
 * Riding out a restart.
 *
 * Every Approve & ship restarts Neo's server, and for those seconds every call
 * fails at the network (status 0) or with nginx's 502/503/504. In hands-free
 * mode that dropped whatever you had just said ("Could not transcribe that",
 * Avery, right after tapping Approve & ship) and silently skipped
 * any reply it tried to read. These are worth waiting out; a real 4xx is not.
 */
export function isTransient(err: unknown): boolean {
  if (err instanceof ApiError) return err.status === 0 || err.status === 502 || err.status === 503 || err.status === 504
  return false
}

/** Default back-off: ~20s in total, which covers a promotion's restart. */
export const RESTART_BACKOFF_MS = [1000, 2000, 3000, 5000, 8000]

export async function retryTransient<T>(
  fn: () => Promise<T>,
  opts: {
    delays?: number[]
    /** False once the caller no longer wants the result (session ended). */
    alive?: () => boolean
    onRetry?: (attempt: number) => void
    sleep?: (ms: number) => Promise<void>
  } = {},
): Promise<T> {
  const delays = opts.delays ?? RESTART_BACKOFF_MS
  const sleep = opts.sleep ?? (ms => new Promise<void>(r => setTimeout(r, ms)))
  for (let attempt = 0; ; attempt++) {
    try {
      return await fn()
    } catch (err) {
      if (!isTransient(err) || attempt >= delays.length) throw err
      if (opts.alive && !opts.alive()) throw err
      opts.onRetry?.(attempt + 1)
      await sleep(delays[attempt])
      if (opts.alive && !opts.alive()) throw err
    }
  }
}
