/**
 * LIVE TRANSCRIPT — words stream into the message box while you talk
 * (Avery: "like the Claude app").
 *
 * Why it matters, in his order: (1) visible proof it is actually listening,
 * (2) the text is editable as it lands, (3) if capture dies halfway, what was
 * already recognized is in the composer and survives — the old path uploaded
 * the whole clip only after you stopped, so a dead take was a lost take.
 *
 * Wire: MediaRecorder timeslice chunks go as binary frames over a same-origin
 * WebSocket to the web app (`/api/transcribe/live`, session cookie, see
 * neo/web/transcribe_live.py), which relays them to Deepgram streaming and
 * sends back `{type: interim|final, text}`. `{type:"stop"}` asks for the last
 * finals; the server answers `done` when they are all out.
 *
 * FALLBACK is the caller's job and is non-negotiable: every caller keeps the
 * whole clip as before, and when `finish()` comes back `ok: false` (socket
 * refused, Deepgram dropped, no `done` in time) it transcribes that clip via
 * the prerecorded POST /api/transcribe exactly as it always did. Live text is
 * an improvement layered on top — never the only path.
 */

/* ------------------------------ pure text ------------------------------ */

/** Join two transcript fragments with exactly one space. */
export function joinText(a: string, b: string): string {
  const x = (a || '').replace(/\s+$/, '')
  const y = (b || '').replace(/^\s+/, '')
  if (!x) return y
  if (!y) return x
  return `${x} ${y}`
}

export type LiveText = { finals: string; interim: string }
export type LiveMsg = { type: 'interim' | 'final'; text: string }

export const EMPTY_LIVE: LiveText = { finals: '', interim: '' }

/** Fold one server message into the running transcript. A final commits its
 *  text and clears the interim it replaces; an interim only ever replaces the
 *  previous interim (Deepgram re-sends the whole current stretch each time). */
export function applyLive(s: LiveText, m: LiveMsg): LiveText {
  if (m.type === 'final') return { finals: joinText(s.finals, m.text), interim: '' }
  return { finals: s.finals, interim: (m.text || '').trim() }
}

/** Everything heard so far, committed or not — what a dying take salvages. */
export function liveAll(s: LiveText): string {
  return joinText(s.finals, s.interim)
}

/**
 * The live text was already committed into `value` as it streamed, but the
 * take ended unclean and the prerecorded transcript of the WHOLE clip is the
 * better answer. Swap it in for the live part rather than appending a second
 * copy. If the user edited the live words (so they are no longer the tail of
 * `value`), their edit wins: the replacement is appended instead, never
 * overwriting anything they typed.
 */
export function replaceLiveSuffix(value: string, live: string, replacement: string): string {
  const v = (value || '').replace(/\s+$/, '')
  const l = (live || '').trim()
  const r = (replacement || '').trim()
  if (!l) return joinText(v, r)
  if (endsWithWords(v, l)) {
    const head = v.slice(0, v.length - l.length)
    return joinText(head, r || l)
  }
  return r ? joinText(v, r) : v
}

/** `v` ends with `l` on a word boundary (so "xHello" doesn't end with "Hello"). */
function endsWithWords(v: string, l: string): boolean {
  if (!v.endsWith(l)) return false
  const before = v.slice(0, v.length - l.length)
  return before === '' || /\s$/.test(before)
}

/** A cancelled take: remove the text it streamed in, if it is still the tail
 *  of `value` untouched. Edited text is the user's now and stays. */
export function removeLiveSuffix(value: string, live: string): string {
  const v = (value || '').replace(/\s+$/, '')
  const l = (live || '').trim()
  if (!l || !endsWithWords(v, l)) return value
  return v.slice(0, v.length - l.length).replace(/\s+$/, '')
}

/* ------------------------------ the client ----------------------------- */

export type LiveOutcome = {
  /** True only when the server confirmed every final was delivered. */
  ok: boolean
  /** Every final received (plus a trailing interim when not ok). */
  text: string
}

export type LiveSession = {
  /** Queue one MediaRecorder chunk (sent once the socket is open). */
  push: (chunk: Blob) => void
  /** End the take: ask for the last finals and wait for them (bounded). */
  finish: (timeoutMs?: number) => Promise<LiveOutcome>
  /** Drop the take: close without waiting. */
  abort: () => void
  /** The transcript so far. */
  text: () => LiveText
  /** True once the live path has failed for this take. */
  failed: () => boolean
}

export type LiveHandlers = {
  onInterim?: (text: string) => void
  onFinal?: (text: string) => void
  /** The live path died mid-take. The caller still holds the clip. */
  onFail?: () => void
}

type WSLike = {
  readyState: number
  binaryType: string
  send: (d: string | Blob | ArrayBuffer) => void
  close: () => void
  onopen: ((e: unknown) => void) | null
  onmessage: ((e: { data: unknown }) => void) | null
  onerror: ((e: unknown) => void) | null
  onclose: ((e: unknown) => void) | null
}
type WSCtor = new (url: string) => WSLike

export function liveTranscriptUrl(loc: { protocol: string; host: string } = window.location): string {
  const proto = loc.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${loc.host}/api/transcribe/live`
}

// After this many consecutive failed takes, stop trying live for a while:
// an environment that can't open the socket (CSP, proxy) shouldn't pay a
// connect attempt on every utterance. It used to be for the PAGE LIFETIME,
// which is how a blip (three takes through a restart) left Avery talking into
// a moving meter with no words appearing until he reloaded (
// handoff from an earlier task). Now it backs off and tries again: one probe take
// after LIVE_COOLDOWN_MS, doubling on each further failure up to the cap.
const MAX_FAILS = 3
export const LIVE_COOLDOWN_MS = 15_000
export const LIVE_COOLDOWN_MAX_MS = 120_000
let consecutiveFails = 0
let disabledUntil = 0
let cooldownMs = LIVE_COOLDOWN_MS
export function _resetLiveFailures(): void {
  consecutiveFails = 0
  disabledUntil = 0
  cooldownMs = LIVE_COOLDOWN_MS
}
function noteFailure(): void {
  consecutiveFails++
  if (consecutiveFails >= MAX_FAILS) {
    disabledUntil = Date.now() + cooldownMs
    cooldownMs = Math.min(cooldownMs * 2, LIVE_COOLDOWN_MAX_MS)
  }
}
function noteSuccess(): void {
  consecutiveFails = 0
  disabledUntil = 0
  cooldownMs = LIVE_COOLDOWN_MS
}
/** Live words are paused after repeated failures: text arrives only once
 *  each utterance ends (the prerecorded path). The UI says so. */
export function liveDegraded(): boolean {
  return Date.now() < disabledUntil
}

/**
 * Open a live take. Returns null when live transcription isn't available
 * (no WebSocket, or it is cooling down after repeated failures) — the caller then just keeps
 * its clip for the prerecorded path, i.e. today's behavior.
 */
export function openLiveTranscript(
  h: LiveHandlers,
  opts: { url?: string; WebSocketImpl?: WSCtor } = {},
): LiveSession | null {
  const Impl: WSCtor | undefined =
    opts.WebSocketImpl ?? (typeof WebSocket !== 'undefined' ? (WebSocket as unknown as WSCtor) : undefined)
  if (!Impl || liveDegraded()) return null
  let ws: WSLike
  try {
    ws = new Impl(opts.url ?? liveTranscriptUrl())
    ws.binaryType = 'arraybuffer'
  } catch {
    noteFailure()
    return null
  }

  let live: LiveText = EMPTY_LIVE
  let failed = false
  let done = false
  let closed = false
  let stopSent = false
  let aborted = false
  const queue: Blob[] = []
  let settle: ((o: LiveOutcome) => void) | null = null

  const outcome = (): LiveOutcome =>
    done && !failed ? { ok: true, text: live.finals } : { ok: false, text: liveAll(live) }

  const resolveIfWaiting = () => {
    if (settle) {
      const s = settle
      settle = null
      s(outcome())
    }
  }

  const fail = () => {
    if (failed || done || aborted) return
    failed = true
    noteFailure()
    h.onFail?.()
    resolveIfWaiting()
  }

  ws.onopen = () => {
    for (const c of queue.splice(0)) {
      try { ws.send(c) } catch { fail() }
    }
    if (stopSent) {
      try { ws.send(JSON.stringify({ type: 'stop' })) } catch { fail() }
    }
  }
  ws.onmessage = e => {
    if (typeof e.data !== 'string') return
    let m: { type?: string; text?: string }
    try { m = JSON.parse(e.data) } catch { return }
    if (m.type === 'interim' || m.type === 'final') {
      live = applyLive(live, { type: m.type, text: m.text || '' })
      if (m.type === 'final') h.onFinal?.((m.text || '').trim())
      else h.onInterim?.(live.interim)
    } else if (m.type === 'done') {
      done = true
      noteSuccess()
      resolveIfWaiting()
    } else if (m.type === 'error') {
      fail()
    }
  }
  ws.onerror = () => fail()
  ws.onclose = () => {
    closed = true
    if (!done) fail()
    resolveIfWaiting()
  }

  return {
    push(chunk) {
      if (failed || done || stopSent || !chunk || chunk.size === 0) return
      if (ws.readyState === 1) {
        try { ws.send(chunk) } catch { fail() }
      } else if (ws.readyState === 0) {
        queue.push(chunk)
      }
    },
    finish(timeoutMs = 2500) {
      if (done || failed || closed) return Promise.resolve(outcome())
      return new Promise<LiveOutcome>(resolve => {
        const timer = setTimeout(() => {
          if (!settle) return
          settle = null
          // No `done` in time: what we have is not known to be complete.
          if (!done) {
            failed = true
            noteFailure()
          }
          try { ws.close() } catch { /* ignore */ }
          resolve(outcome())
        }, timeoutMs)
        settle = o => {
          clearTimeout(timer)
          resolve(o)
        }
        if (!stopSent) {
          stopSent = true
          if (ws.readyState === 1) {
            try { ws.send(JSON.stringify({ type: 'stop' })) } catch { fail() }
          }
          // CONNECTING: onopen flushes the queue, then sends stop.
        }
      })
    },
    abort() {
      aborted = true
      stopSent = true
      queue.length = 0
      settle = null
      try { ws.close() } catch { /* ignore */ }
    },
    text: () => live,
    failed: () => failed,
  }
}
