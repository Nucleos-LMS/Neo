/**
 * HANDS-FREE SESSION RECORDER (Avery: "record every session, audio
 * and the video of what's happening, so you hear my mic and what you're
 * saying back, and then debug them - just on my account").
 *
 * Hands-free bugs (self-interruption on speaker, cards that don't press, task
 * jumps that don't land) don't reproduce from code. For an OPTED-IN account
 * (user_settings.voice_debug_recording, set only by a super admin, checked
 * again server-side on every upload) this records, while hands-free is on:
 *
 *  - the mic: a MediaRecorder on the SAME stream hands-free already owns
 *    (never a second getUserMedia — iOS mutes the first), rotated every ~10s
 *    so every chunk is a standalone, playable file;
 *  - Neo's voice: every TTS clip played (the server copies it from its own
 *    stash by key — nothing is re-uploaded from the phone), with start / end /
 *    pause timestamps;
 *  - a JSON-lines timeline: barge-gate decisions, mode changes, utterances,
 *    transcripts, routing, card presses, navigation, mic heals, play()
 *    rejections, window errors, failed fetches;
 *  - "video": iOS web can't screen-record, so a sanitized DOM snapshot of the
 *    visible thread + composer on significant events and every ~5s, which
 *    tools/voice_session.py renders to frames in headless Chromium.
 *
 * Uploads are batched and queued; a flaky network retries with backoff and,
 * past a cap, drops the OLDEST data (and says so in the timeline). Nothing
 * here ever throws into the engine: every entry point is a no-op while not
 * recording.
 *
 * The pure pieces (UploadQueue, BargeTrace, sanitizeSnapshot, scrubUrl) are
 * exported for tests.
 */
import { bargeThreshold, BARGE_LEARN_MS, BARGE_TRIP_MS, type BargeGate } from './bargeGate'

export type RecEvent = { t: number; type: string } & Record<string, unknown>

const API = '/api/voice-sessions'
export const MIC_ROTATE_MS = 10_000
export const SNAPSHOT_EVERY_MS = 5_000
/** Event-triggered snapshots no closer together than this. */
export const SNAPSHOT_MIN_GAP_MS = 800
export const FLUSH_EVERY_MS = 3_000
export const BATCH_MAX_BYTES = 1_500_000
export const SNAPSHOT_MAX_CHARS = 250_000
/** A switch to another thread (lib/voiceCarry) within this long continues the
 *  same recorded session instead of starting a new one. */
export const CONTINUE_MS = 60_000
/** Larger than nginx's 5m body limit on some locations: don't even try. */
export const BLOB_MAX_BYTES = 4_500_000

/* ------------------------------------------------------------------------ */
/* Pure: a capped FIFO. Past the cap the OLDEST goes — the newest data is the  */
/* moment the bug just happened.                                               */
/* ------------------------------------------------------------------------ */

export class UploadQueue<T> {
  private items: { v: T; bytes: number }[] = []
  private bytes = 0
  dropped = 0
  private maxItems: number
  private maxBytes: number
  constructor(maxItems: number, maxBytes: number) {
    this.maxItems = maxItems
    this.maxBytes = maxBytes
  }

  get length() { return this.items.length }
  get size() { return this.bytes }

  push(v: T, bytes: number) {
    this.items.push({ v, bytes })
    this.bytes += bytes
    while (this.items.length > 1 && (this.items.length > this.maxItems || this.bytes > this.maxBytes)) {
      const old = this.items.shift()!
      this.bytes -= old.bytes
      this.dropped += 1
    }
  }

  /** Remove and return up to `maxBytes` worth from the front (at least one). */
  take(maxBytes: number): T[] {
    const out: T[] = []
    let n = 0
    while (this.items.length) {
      const head = this.items[0]
      if (out.length && n + head.bytes > maxBytes) break
      this.items.shift()
      this.bytes -= head.bytes
      n += head.bytes
      out.push(head.v)
    }
    return out
  }

  /** Put a failed batch back at the FRONT (order kept), still capped. */
  requeue(vs: T[], sizeOf: (v: T) => number) {
    const back = vs.map(v => ({ v, bytes: sizeOf(v) }))
    this.items = [...back, ...this.items]
    this.bytes += back.reduce((a, b) => a + b.bytes, 0)
    while (this.items.length > 1 && (this.items.length > this.maxItems || this.bytes > this.maxBytes)) {
      const old = this.items.shift()!
      this.bytes -= old.bytes
      this.dropped += 1
    }
  }
}

/** Retry delay after `fails` consecutive failed uploads. */
export function backoffMs(fails: number): number {
  if (fails <= 0) return 0
  return Math.min(60_000, 2_000 * 2 ** (fails - 1))
}

/* ------------------------------------------------------------------------ */
/* Pure: barge-gate decisions. The gate runs at 50Hz; logging every frame     */
/* would be noise. What a debugger needs is WHY it tripped, every time it     */
/* almost did and didn't, and a once-a-second picture of what it was hearing. */
/* ------------------------------------------------------------------------ */

const r4 = (x: number) => Math.round(x * 10_000) / 10_000

export class BargeTrace {
  private winStart = -1
  private max = 0
  private sum = 0
  private n = 0
  private runMax = 0
  private runRms = 0
  private learnNoted = false
  private windowMs: number
  constructor(windowMs = 1_000) {
    this.windowMs = windowMs
  }

  reset() {
    this.winStart = -1
    this.max = this.sum = this.n = 0
    this.runMax = this.runRms = 0
    this.learnNoted = false
  }

  /** Call AFTER stepBargeGate with what it returned. `ambient`: the room level. */
  feed(g: BargeGate, rms: number, tripped: boolean, now: number, ambient: number): RecEvent[] {
    const out: RecEvent[] = []
    const thr = bargeThreshold(g)
    const state = { rms: r4(rms), thr: r4(thr), floor: r4(g.floor), peak: r4(g.peak), ambient: r4(ambient), voicedMs: Math.round(g.voicedMs), elapsedMs: Math.round(g.elapsedMs) }
    if (this.winStart < 0) this.winStart = now
    this.max = Math.max(this.max, rms)
    this.sum += rms
    this.n += 1
    if (tripped) {
      out.push({ t: 0, type: 'barge_trip', ...state, why: `voiced ${Math.round(g.voicedMs)}ms >= ${BARGE_TRIP_MS}ms above thr`, runMaxRms: r4(Math.max(this.runMax, rms)) })
      this.runMax = this.runRms = 0
      return out
    }
    const learning = g.elapsedMs <= BARGE_LEARN_MS
    if (learning && rms > thr && !this.learnNoted) {
      this.learnNoted = true
      out.push({ t: 0, type: 'barge_ignored', ...state, why: `loud during the ${BARGE_LEARN_MS}ms learn window` })
    }
    if (!learning) this.learnNoted = false
    if (g.voicedMs > 0) {
      this.runMax = Math.max(this.runMax, g.voicedMs)
      this.runRms = Math.max(this.runRms, rms)
    } else if (this.runMax > 0) {
      out.push({ t: 0, type: 'barge_near', ...state, why: `voiced run peaked at ${Math.round(this.runMax)}ms < ${BARGE_TRIP_MS}ms`, runMaxRms: r4(this.runRms) })
      this.runMax = this.runRms = 0
    }
    if (now - this.winStart >= this.windowMs) {
      out.push({ t: 0, type: 'barge_window', ...state, maxRms: r4(this.max), meanRms: r4(this.sum / Math.max(1, this.n)) })
      this.winStart = now
      this.max = this.sum = this.n = 0
    }
    return out
  }
}

/* ------------------------------------------------------------------------ */
/* Pure: sanitization. A snapshot is the user's screen — keep what explains a */
/* bug (structure, text, classes, aria labels) and drop anything secret.      */
/* ------------------------------------------------------------------------ */

const SECRET_PARAM_RE = /([?&](?:sig|token|access_token|code|key|auth|session)=)[^&#"'\s]*/gi

export function scrubUrl(u: string): string {
  return String(u || '').replace(SECRET_PARAM_RE, '$1[redacted]')
}

/** The server-side stash key of a TTS clip URL (/api/tts/audio/<key>) — the
 *  server copies Neo's audio from its own stash by this key. */
export function ttsKeyOf(url: string): string {
  // /api/tts/stream/<key> too: a streamed clip is stashed under the same key
  // once complete (neo/web/tts.py), so the recorder copies it the same way.
  const m = /\/api\/tts\/(?:audio|stream)\/([A-Za-z0-9_-]{1,64})/.exec(String(url || ''))
  return m ? m[1] : ''
}

/** Text that looks like a credential (API keys, bearer tokens). */
export function scrubText(s: string): string {
  return String(s || '')
    .replace(/\b(?:sk-ant-|xox[abpr]-|ghp_|gho_|github_pat_)[A-Za-z0-9_-]{8,}/g, '[redacted]')
    .replace(/(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}/gi, '$1[redacted]')
}

const DROP_TAGS = 'script,noscript,iframe,object,embed,template,link[rel="preload"],link[rel="modulepreload"],meta,canvas,video,audio'
const URL_ATTRS = ['href', 'src', 'action', 'poster', 'srcset', 'data-src']

export type SnapshotOpts = {
  /** Viewport band; message rows ([data-mid]) entirely outside it are elided. */
  viewport?: { top: number; bottom: number }
  maxChars?: number
}

/** Sanitized outerHTML of `root`: no scripts/iframes/media, no event
 *  handlers, no password fields at all, no input VALUES except the composer
 *  (data-voice-composer / the hands-free buffer is what the person said),
 *  secrets scrubbed from URLs and text. Off-screen message rows become a
 *  one-line placeholder so a long thread stays small. */
export function sanitizeSnapshot(root: Element, opts: SnapshotOpts = {}): string {
  const max = opts.maxChars ?? SNAPSHOT_MAX_CHARS
  // Decide what's off-screen on the LIVE tree (a clone has no layout).
  const offscreen = new Set<number>()
  const liveRows = Array.from(root.querySelectorAll('[data-mid]'))
  if (opts.viewport) {
    liveRows.forEach((el, i) => {
      const r = el.getBoundingClientRect()
      if (r.height > 0 && (r.bottom < opts.viewport!.top - 200 || r.top > opts.viewport!.bottom + 200)) offscreen.add(i)
    })
  }
  const clone = root.cloneNode(true) as Element
  const rows = Array.from(clone.querySelectorAll('[data-mid]'))
  rows.forEach((el, i) => {
    if (!offscreen.has(i)) return
    const ph = el.ownerDocument.createElement('div')
    ph.setAttribute('data-mid', el.getAttribute('data-mid') || '')
    ph.setAttribute('data-rec-elided', '1')
    el.replaceWith(ph)
  })
  clone.querySelectorAll(DROP_TAGS).forEach(e => e.remove())
  clone.querySelectorAll('input[type="password" i], input[autocomplete*="password" i], [data-rec-private]').forEach(e => e.remove())
  const all = [clone, ...Array.from(clone.querySelectorAll('*'))]
  for (const el of all) {
    for (const a of Array.from(el.attributes)) {
      const n = a.name.toLowerCase()
      if (n.startsWith('on') || n === 'srcdoc' || n === 'nonce' || n === 'integrity') el.removeAttribute(a.name)
      else if (n === 'style' && /url\(/i.test(a.value)) el.setAttribute(a.name, a.value.replace(/url\([^)]*\)/gi, 'none'))
      else if (URL_ATTRS.includes(n)) {
        const v = a.value
        el.setAttribute(a.name, v.startsWith('data:') ? '' : scrubUrl(v))
      }
    }
    const tag = el.tagName.toLowerCase()
    if (tag === 'input') {
      const type = (el.getAttribute('type') || 'text').toLowerCase()
      if (!['checkbox', 'radio', 'button', 'submit'].includes(type)) el.removeAttribute('value')
    }
  }
  let html = scrubText(clone.outerHTML)
  if (html.length > max) html = html.slice(0, max) + '<!-- truncated -->'
  return html
}

/* ------------------------------------------------------------------------ */
/* The recorder (one per page: a voice thread switch keeps the session).      */
/* ------------------------------------------------------------------------ */

type Blob_ = { kind: 'mic'; blob: Blob; t: number; seq: number; run: number }
type Snap = { t: number; reason: string; html: string; w: number; h: number; scrollY: number; same?: boolean }

export type RecorderDeps = {
  fetch: typeof fetch
  now: () => number
  doc: () => Document | null
  setInterval: (fn: () => void, ms: number) => number
  clearInterval: (id: number) => void
  setTimeout: (fn: () => void, ms: number) => number
  clearTimeout: (id: number) => void
  newRecorder: (stream: MediaStream) => MediaRecorder | null
}

function defaultDeps(): RecorderDeps {
  const nativeFetch = typeof window !== 'undefined' ? window.fetch.bind(window) : (fetch as typeof fetch)
  return {
    fetch: nativeFetch,
    now: () => Date.now(),
    doc: () => (typeof document !== 'undefined' ? document : null),
    setInterval: (fn, ms) => window.setInterval(fn, ms),
    clearInterval: id => window.clearInterval(id),
    setTimeout: (fn, ms) => window.setTimeout(fn, ms),
    clearTimeout: id => window.clearTimeout(id),
    newRecorder: stream => {
      if (typeof MediaRecorder === 'undefined') return null
      const want = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus']
      const mime = want.find(m => { try { return MediaRecorder.isTypeSupported(m) } catch { return false } })
      try { return mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream) } catch { return null }
    },
  }
}

export function newSessionId(now = Date.now()): string {
  const rnd = Math.random().toString(36).slice(2, 10)
  const d = new Date(now).toISOString().replace(/[-:]/g, '').replace(/\.\d+Z$/, 'Z').replace('T', '-')
  return `hf-${d}-${rnd}`
}

export class VoiceSessionRecorder {
  private d: RecorderDeps
  sessionId: string | null = null
  private active = false
  private endedAt = 0
  private enabledCache: { v: boolean; at: number } | null = null
  private events = new UploadQueue<RecEvent>(20_000, 4_000_000)
  private snaps = new UploadQueue<Snap>(400, 12_000_000)
  private blobs = new UploadQueue<Blob_>(60, 30_000_000)
  private fails = 0
  private nextTryAt = 0
  private flushing = false
  private flushTimer: number | null = null
  private snapTimer: number | null = null
  private lastSnapAt = 0
  private lastHtml = ''
  private meta: Record<string, unknown> = {}
  private metaSent = false
  private listeners = new Set<() => void>()
  private unhook: (() => void) | null = null
  // mic rotation
  private micStream: MediaStream | null = null
  private micRec: MediaRecorder | null = null
  private micTimer: number | null = null
  private micSeq = 0
  private micRun = 0
  private reportedDrops = 0
  /** Set by tests / the CLI-less console: force recording without the check. */
  bargeTrace = new BargeTrace()

  constructor(deps?: Partial<RecorderDeps>) {
    this.d = { ...defaultDeps(), ...(deps || {}) } as RecorderDeps
  }

  get recording() { return this.active }

  subscribe(fn: () => void): () => void {
    this.listeners.add(fn)
    return () => { this.listeners.delete(fn) }
  }
  private emit() { for (const f of this.listeners) { try { f() } catch { /* ignore */ } } }

  /** Does the SERVER say this account records? Cached a minute. Never throws. */
  async enabled(): Promise<boolean> {
    const c = this.enabledCache
    if (c && this.d.now() - c.at < 60_000) return c.v
    try {
      const r = await this.d.fetch(`${API}/status`, { credentials: 'include', headers: { Accept: 'application/json' } })
      const v = r.ok ? !!((await r.json()) as { enabled?: boolean }).enabled : false
      this.enabledCache = { v, at: this.d.now() }
      return v
    } catch {
      return false
    }
  }

  /** Hands-free started. Starts (or, after a voice thread switch, continues)
   *  a recorded session if the account is opted in. With a fresh cached
   *  answer it starts SYNCHRONOUSLY, so nothing from the first frames (the
   *  mic opening) is missed. */
  async begin(meta: Record<string, unknown> = {}): Promise<boolean> {
    if (this.active) {
      this.event('session_continue', meta)
      return true
    }
    const c = this.enabledCache
    const fresh = c && this.d.now() - c.at < 60_000 ? c.v : null
    if (!(fresh ?? (await this.enabled()))) return false
    if (this.active) return true
    const now = this.d.now()
    const resume = !!this.sessionId && now - this.endedAt < CONTINUE_MS
    if (!resume) {
      this.sessionId = newSessionId(now)
      this.metaSent = false
      this.lastHtml = ''
      this.micSeq = 0
      this.micRun = 0
    }
    const nav = typeof navigator !== 'undefined' ? navigator : null
    this.meta = {
      ...this.meta,
      started_at: this.meta.started_at && resume ? this.meta.started_at : now,
      user_agent: nav?.userAgent ?? '',
      platform: (nav as unknown as { platform?: string })?.platform ?? '',
      app_version: (import.meta as unknown as { env?: Record<string, string> }).env?.VITE_BUILD_VERSION ?? '',
    }
    this.active = true
    this.bargeTrace.reset()
    this.event(resume ? 'session_resume' : 'session_start', { ...meta, path: this.path() })
    this.hookWindow()
    this.flushTimer = this.d.setInterval(() => { void this.flush() }, FLUSH_EVERY_MS)
    this.snapTimer = this.d.setInterval(() => this.snapshot('tick'), SNAPSHOT_EVERY_MS)
    this.snapshot('start', true)
    this.emit()
    return true
  }

  /** Hands-free ended. `carry`: a voice thread switch — the next begin()
   *  within CONTINUE_MS continues this session. */
  end(reason: string, carry = false) {
    if (!this.active) return
    this.event('session_end', { reason, carry, path: this.path() })
    this.snapshot('end', true)
    this.detachMic()
    this.unhook?.()
    this.unhook = null
    if (this.flushTimer != null) this.d.clearInterval(this.flushTimer)
    if (this.snapTimer != null) this.d.clearInterval(this.snapTimer)
    this.flushTimer = this.snapTimer = null
    this.active = false
    this.endedAt = carry ? this.d.now() : 0
    // Last data out the door (the mic's final chunk lands a beat later and
    // is flushed by its own onstop).
    void this.flush(true)
    this.emit()
  }

  private lastInterim = ''
  private lastInterimAt = 0
  /** Live (streaming) transcript, at most twice a second and only on change. */
  interim(text: string) {
    if (!this.active || text === this.lastInterim) return
    const now = this.d.now()
    if (text && now - this.lastInterimAt < 500) return
    this.lastInterim = text
    this.lastInterimAt = now
    this.event('interim', { text: text.slice(-500) })
  }

  event(type: string, data: Record<string, unknown> = {}) {
    if (!this.active) return
    try {
      const e = { ...data, t: this.d.now(), type } as RecEvent
      const s = JSON.stringify(e)
      this.events.push(e, s.length)
    } catch { /* unserializable: skip */ }
  }

  /** A sanitized DOM picture. `force` skips the min-gap throttle. */
  snapshot(reason: string, force = false) {
    if (!this.active) return
    const doc = this.d.doc()
    if (!doc?.body) return
    const now = this.d.now()
    if (!force && reason !== 'tick' && now - this.lastSnapAt < SNAPSHOT_MIN_GAP_MS) return
    this.lastSnapAt = now
    try {
      const root = doc.getElementById('root') ?? doc.body
      const w = doc.defaultView?.innerWidth ?? 0
      const h = doc.defaultView?.innerHeight ?? 0
      const html = sanitizeSnapshot(root, { viewport: { top: 0, bottom: h || 10_000 } })
      const scrollY = Math.round(doc.defaultView?.scrollY ?? 0)
      if (html === this.lastHtml) {
        this.snaps.push({ t: now, reason, html: '', w, h, scrollY, same: true }, 80)
        return
      }
      this.lastHtml = html
      this.snaps.push({ t: now, reason, html, w, h, scrollY }, html.length + 80)
    } catch (e) {
      this.event('snapshot_failed', { error: String(e).slice(0, 200) })
    }
  }

  /* ----------------------------- the mic ------------------------------ */

  /** Record `stream` (the one hands-free owns). Called on every supervisor
   *  tick; only acts when the stream changed or its recorder died. */
  syncMic(stream: MediaStream | null) {
    if (!this.active) return
    if (stream === this.micStream && (this.micRec?.state === 'recording' || !stream)) return
    if (stream !== this.micStream) this.detachMic()
    if (!stream) return
    const track = stream.getAudioTracks?.()[0]
    if (!track || track.readyState === 'ended') return
    this.micStream = stream
    this.micRun += 1
    this.event('mic_rec_start', { run: this.micRun })
    this.rotateMic()
  }

  private rotateMic() {
    const stream = this.micStream
    if (!stream || !this.active) return
    const rec = this.d.newRecorder(stream)
    if (!rec) {
      this.event('mic_rec_unavailable', {})
      this.micStream = null
      return
    }
    const startedAt = this.d.now()
    const seq = this.micSeq++
    const run = this.micRun
    const parts: Blob[] = []
    rec.ondataavailable = (e: BlobEvent) => { if (e.data && e.data.size) parts.push(e.data) }
    rec.onstop = () => {
      if (!parts.length) return
      const blob = new Blob(parts, { type: rec.mimeType || parts[0].type || 'audio/webm' })
      if (blob.size > BLOB_MAX_BYTES) return
      this.blobs.push({ kind: 'mic', blob, t: startedAt, seq, run }, blob.size)
      void this.flush()
    }
    try {
      rec.start()
    } catch (e) {
      this.event('mic_rec_failed', { error: String(e).slice(0, 200) })
      this.micStream = null
      return
    }
    this.micRec = rec
    this.micTimer = this.d.setTimeout(() => {
      if (this.micRec !== rec) return
      try { rec.stop() } catch { /* gone */ }
      this.micRec = null
      // Next chunk starts right away: each file is standalone and playable.
      this.rotateMic()
    }, MIC_ROTATE_MS)
  }

  detachMic() {
    if (this.micTimer != null) this.d.clearTimeout(this.micTimer)
    this.micTimer = null
    const rec = this.micRec
    this.micRec = null
    this.micStream = null
    if (rec && rec.state !== 'inactive') { try { rec.stop() } catch { /* gone */ } }
  }

  /* ---------------------------- window hooks -------------------------- */

  private path(): string {
    const doc = this.d.doc()
    return doc?.location ? scrubUrl(doc.location.pathname + doc.location.search) : ''
  }

  private hookWindow() {
    if (typeof window === 'undefined' || this.unhook) return
    const onErr = (e: ErrorEvent) => this.event('window_error', {
      message: scrubText(String(e.message || '')).slice(0, 500),
      source: scrubUrl(String(e.filename || '')), line: e.lineno, col: e.colno,
      stack: scrubText(String((e.error as Error | undefined)?.stack || '')).slice(0, 2000),
    })
    const onRej = (e: PromiseRejectionEvent) => {
      const r = e.reason as { message?: string; stack?: string; name?: string } | undefined
      this.event('unhandled_rejection', {
        name: r?.name ?? '', message: scrubText(String(r?.message ?? r ?? '')).slice(0, 500),
        stack: scrubText(String(r?.stack ?? '')).slice(0, 2000),
      })
    }
    const onVis = () => this.event('visibility', { state: document.visibilityState })
    window.addEventListener('error', onErr)
    window.addEventListener('unhandledrejection', onRej)
    document.addEventListener('visibilitychange', onVis)
    // Failed fetches anywhere in the app (except our own uploads).
    const orig = window.fetch
    const self = this
    const wrapped: typeof fetch = async function (input: RequestInfo | URL, init?: RequestInit) {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : (input as Request).url
      const mine = url.includes(API)
      const t0 = Date.now()
      try {
        const res = await orig.call(window, input, init)
        if (!mine && !res.ok) self.event('fetch_failed', { url: scrubUrl(url).slice(0, 300), method: init?.method || 'GET', status: res.status, ms: Date.now() - t0 })
        return res
      } catch (err) {
        if (!mine) self.event('fetch_failed', { url: scrubUrl(url).slice(0, 300), method: init?.method || 'GET', error: String((err as Error)?.name || err).slice(0, 200), ms: Date.now() - t0 })
        throw err
      }
    }
    window.fetch = wrapped
    this.unhook = () => {
      window.removeEventListener('error', onErr)
      window.removeEventListener('unhandledrejection', onRej)
      document.removeEventListener('visibilitychange', onVis)
      if (window.fetch === wrapped) window.fetch = orig
    }
  }

  /* ------------------------------ upload ------------------------------ */

  async flush(force = false): Promise<void> {
    const sid = this.sessionId
    if (!sid || this.flushing) return
    if (!force && this.d.now() < this.nextTryAt) return
    this.flushing = true
    try {
      const dropped = this.events.dropped + this.snaps.dropped + this.blobs.dropped
      if (dropped > this.reportedDrops) {
        // Said in the timeline itself, so a gap is never mistaken for silence.
        const e = { t: this.d.now(), type: 'upload_dropped', events: this.events.dropped, snapshots: this.snaps.dropped, blobs: this.blobs.dropped }
        this.events.push(e, 120)
        this.reportedDrops = dropped
      }
      while (this.events.length || this.snaps.length || !this.metaSent) {
        const ev = this.events.take(BATCH_MAX_BYTES / 3)
        const sn = this.snaps.take(BATCH_MAX_BYTES - ev.reduce((a, e) => a + JSON.stringify(e).length, 0))
        const body = JSON.stringify({ meta: this.metaSent ? undefined : this.meta, events: ev, snapshots: sn })
        let ok = false
        let fatal = false
        try {
          const r = await this.d.fetch(`${API}/${sid}/batch`, {
            method: 'POST', credentials: 'include', keepalive: body.length < 60_000,
            headers: { 'Content-Type': 'application/json', Accept: 'application/json' }, body,
          })
          ok = r.ok
          // 403 = the account isn't (any longer) opted in: stop, don't retry.
          fatal = r.status === 403 || r.status === 401 || r.status === 507
        } catch { ok = false }
        if (fatal) { this.stopForGood(); return }
        if (!ok) {
          this.events.requeue(ev, e => JSON.stringify(e).length)
          this.snaps.requeue(sn, s => s.html.length + 80)
          this.fail()
          return
        }
        this.metaSent = true
        this.fails = 0
      }
      while (this.blobs.length) {
        const [b] = this.blobs.take(0)
        const q = `kind=mic&t=${b.t}&seq=${b.seq}&run=${b.run}`
        let ok = false
        let fatal = false
        try {
          const r = await this.d.fetch(`${API}/${sid}/blob?${q}`, {
            method: 'POST', credentials: 'include', headers: { 'Content-Type': b.blob.type || 'application/octet-stream' }, body: b.blob,
          })
          ok = r.ok
          fatal = r.status === 403 || r.status === 401 || r.status === 507
          if (r.status === 413) ok = true // never retry a body the server refuses
        } catch { ok = false }
        if (fatal) { this.stopForGood(); return }
        if (!ok) {
          this.blobs.requeue([b], x => x.blob.size)
          this.fail()
          return
        }
      }
    } finally {
      this.flushing = false
    }
  }

  private fail() {
    this.fails += 1
    this.nextTryAt = this.d.now() + backoffMs(this.fails)
  }

  private stopForGood() {
    this.enabledCache = { v: false, at: this.d.now() }
    if (this.active) this.end('server_refused')
    this.sessionId = null
  }
}

/** The page's recorder. */
export const voiceRec = new VoiceSessionRecorder()

/** Timeline hook for code outside the provider (card voice, navigation).
 *  A no-op unless a session is recording. */
export function voiceTrace(type: string, data: Record<string, unknown> = {}) {
  voiceRec.event(type, data)
}
