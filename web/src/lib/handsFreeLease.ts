/**
 * One live hands-free session per ACCOUNT, across every copy of the app.
 *
 * Only the thread that is open talks; after navigating away the old one never
 * keeps talking. But two copies of the app can run hands-free on one phone (a
 * fresh page load opens a second). Both would read aloud, a barge would stop
 * only one, and the older copy would keep reading after a move to another
 * thread. Teardown on unmount (HandsFreeProvider) can't reach another
 * copy, so the server holds a lease (/api/handsfree/lease):
 *
 *  - starting a session CLAIMS it (the newest session always wins);
 *  - a live session HEARTBEATS every few seconds; `owner:false` means another
 *    copy took over, and this one ends its session at once;
 *  - copies sharing storage also hear the claim instantly (BroadcastChannel).
 *
 * The instance id is per page load (module memory), so a voice thread switch
 * inside one copy re-claims with the SAME id and never supersedes itself.
 */

export const LEASE_BEAT_MS = 4_000

function randomId(): string {
  try {
    const a = new Uint8Array(12)
    crypto.getRandomValues(a)
    return Array.from(a, b => b.toString(16).padStart(2, '0')).join('')
  } catch {
    return `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 12)}`
  }
}

let instance = randomId()
export function leaseInstance(): string {
  return instance
}

type Fetcher = (body: Record<string, unknown>) => Promise<{ owner?: boolean } | null>

const httpLease: Fetcher = async body => {
  try {
    const r = await fetch('/api/handsfree/lease', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    if (!r.ok) return null
    return await r.json()
  } catch {
    return null
  }
}

let fetcher: Fetcher = httpLease
let channel: BroadcastChannel | null | undefined

function bc(): BroadcastChannel | null {
  if (channel !== undefined) return channel
  try {
    channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('neo-handsfree') : null
  } catch {
    channel = null
  }
  return channel
}

/**
 * Hold the lease while a session runs. `onSuperseded` fires (once) when
 * another copy has claimed it. Returns the release function.
 *
 * Unknown answers (offline, a 5xx, a restart) never end a session: only an
 * explicit `owner:false` does. A dropped network must not silence you.
 */
export function holdLease(onSuperseded: () => void, beatMs = LEASE_BEAT_MS): () => void {
  const me = instance
  let done = false
  const lose = () => {
    if (done) return
    done = true
    cleanup()
    onSuperseded()
  }
  const ch = bc()
  const onMsg = (e: MessageEvent) => {
    const d = e.data as { type?: string; instance?: string } | null
    if (d?.type === 'claim' && d.instance && d.instance !== me) lose()
  }
  ch?.addEventListener('message', onMsg)
  try { ch?.postMessage({ type: 'claim', instance: me }) } catch { /* closed */ }
  const check = (claim: boolean) => {
    void fetcher({ instance: me, claim }).then(r => {
      if (!done && r && r.owner === false) lose()
    })
  }
  check(true)
  const timer = setInterval(() => check(false), beatMs)
  function cleanup() {
    clearInterval(timer)
    ch?.removeEventListener('message', onMsg)
  }
  return () => {
    if (done) return
    done = true
    cleanup()
  }
}

/** Tests only. */
export function _setLeaseFetcher(f: Fetcher | null, id?: string): void {
  fetcher = f ?? httpLease
  if (id) instance = id
  channel = undefined
}
