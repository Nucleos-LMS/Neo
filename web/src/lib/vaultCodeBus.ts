/**
 * ONE PATH FOR "TYPE MY AUTHENTICATOR CODE INTO THE BROWSER".
 *
 * Avery: "On an MFA card, I want you to be functional …
 * merge both of these things in a common component." The thread's code card
 * (OtpCard) only showed and copied the code, while the browser's key button
 * (PaneVault) typed it. Both now go through this bus. Whichever browser
 * window is open for the session (the docked pane in the SPA or the pop-out
 * /browser-session page) listens, fetches the code for that vault entry over
 * the viewer's OWN session and types it over its own socket. The card never
 * holds a socket, and the seed never reaches any browser.
 *
 * Transport: a same-origin BroadcastChannel (which reaches the pop-out
 * window too) plus a window event for the same document. A listener that
 * typed the code acks with its request id, so the card can say honestly
 * whether anything received it.
 */

export const VAULT_CODE_CHANNEL = 'neo-vault-code'
export const VAULT_CODE_EVENT = 'neo:vault-code'

export type VaultCodeRequest = { kind: 'type'; id: string; entryId: string }
export type VaultCodeAck = { kind: 'ack'; id: string; ok: boolean; note?: string }
/** Sent the moment a window takes a request, before its code fetch, so a
 *  deferring window knows to stand down. */
export type VaultCodeClaim = { kind: 'claim'; id: string }

type Msg = VaultCodeRequest | VaultCodeAck | VaultCodeClaim

function channel(): BroadcastChannel | null {
  try {
    return typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel(VAULT_CODE_CHANNEL)
  } catch {
    return null
  }
}

/** Ask an open browser window to type entryId's current code. Resolves with
 *  the first ack, or {ok:false} when no window answers within timeoutMs. */
export function requestTypeCode(entryId: string, timeoutMs = 4000): Promise<VaultCodeAck> {
  const id = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
  const req: VaultCodeRequest = { kind: 'type', id, entryId: String(entryId) }
  return new Promise(resolve => {
    const ch = channel()
    let done = false
    const finish = (a: VaultCodeAck) => {
      if (done) return
      done = true
      window.removeEventListener(VAULT_CODE_EVENT, onWin as EventListener)
      try { ch?.close() } catch { /* closed */ }
      resolve(a)
    }
    const onMsg = (m: Msg | undefined) => {
      if (m && m.kind === 'ack' && m.id === id) finish(m)
    }
    const onWin = (ev: CustomEvent<Msg>) => onMsg(ev.detail)
    if (ch) ch.onmessage = ev => onMsg(ev.data as Msg)
    window.addEventListener(VAULT_CODE_EVENT, onWin as EventListener)
    window.setTimeout(
      () => finish({ kind: 'ack', id, ok: false, note: 'No browser window is open for this. Open it from the browser card, then tap again.' }),
      timeoutMs,
    )
    try { ch?.postMessage(req) } catch { /* no channel */ }
    window.dispatchEvent(new CustomEvent(VAULT_CODE_EVENT, { detail: req }))
  })
}

/** Listen for requests. handler types the code and returns the ack's ok/note.
 *  Returns an unsubscribe. */
export function onTypeCodeRequest(
  handler: (entryId: string) => Promise<{ ok: boolean; note?: string }>,
  opts: { deferMs?: number } = {},
): () => void {
  const ch = channel()
  const seen = new Set<string>()
  const answered = new Set<string>()
  const reply = (a: VaultCodeAck | VaultCodeClaim) => {
    try { ch?.postMessage(a) } catch { /* no channel */ }
    window.dispatchEvent(new CustomEvent(VAULT_CODE_EVENT, { detail: a }))
  }
  const run = (m: VaultCodeRequest) => {
    // A deferring listener (the pop-out) stands down when the docked pane
    // already answered, so one tap never types the code twice.
    if (answered.has(m.id)) return
    answered.add(m.id)
    reply({ kind: 'claim', id: m.id })
    void handler(m.entryId).then(
      r => reply({ kind: 'ack', id: m.id, ok: r.ok, note: r.note }),
      e => reply({ kind: 'ack', id: m.id, ok: false, note: String((e as Error)?.message || e) }),
    )
  }
  const handle = (m: Msg | undefined) => {
    if (!m) return
    if (m.kind === 'ack' || m.kind === 'claim') { answered.add(m.id); return }
    if (m.kind !== 'type' || seen.has(m.id)) return
    seen.add(m.id) // the same request can arrive on both transports
    if (opts.deferMs) window.setTimeout(() => run(m), opts.deferMs)
    else run(m)
  }
  const onWin = (ev: Event) => handle((ev as CustomEvent<Msg>).detail)
  if (ch) ch.onmessage = ev => handle(ev.data as Msg)
  window.addEventListener(VAULT_CODE_EVENT, onWin)
  return () => {
    window.removeEventListener(VAULT_CODE_EVENT, onWin)
    try { ch?.close() } catch { /* closed */ }
  }
}
