import { useSyncExternalStore } from 'react'

/**
 * THE "SENT" CHIME (earcon; own path).
 *
 * WHY THIS IS ITS OWN MODULE (Avery: "the sent sound doesn't play
 * on every send, especially auto-send"). The chime used to play on the
 * hands-free TTS <audio> element. Right after a send, the provider releases
 * the floor and the interrupted read RESUMES (cursor_resume why:interjection)
 * on that same element a couple of ms later: its new src aborted the chime's
 * play(). The recorder sessions show it plainly, every time:
 *   auto_send -> send -> state waiting -> cursor_resume -> tts_play
 *   -> play_rejected {what: 'sent_chime', name: 'AbortError'}
 * (many times over one week).
 * Auto-send hit it most because Avery usually auto-sends after talking over a
 * read, so there is almost always a read waiting to resume.
 *
 * So the chime never touches the TTS element again. It plays through Web
 * Audio on an AudioContext that is already running (hands-free's mic
 * analyser context, or this module's own one unlocked in a tap) — Web Audio
 * mixes with a playing media element instead of fighting it for the one
 * iOS media session. A dedicated <audio> element (never the TTS one) is the
 * fallback when no running context exists.
 *
 * Setting: "Play a sound when a message sends" (`sent_chime`, default ON),
 * stored with the person's settings and mirrored into localStorage like
 * lib/dictationAutoSend, so a flip reaches a live session immediately.
 */
export const SENT_SRC = `${import.meta.env.BASE_URL}sent.wav`

const KEY = 'echo.sentChime.v1'
const listeners = new Set<() => void>()

/** Default ON: only an explicit '0' turns it off. */
export function sentChimeSetting(): boolean {
  try {
    return localStorage.getItem(KEY) !== '0'
  } catch {
    return true
  }
}

/** Mirror the server value. Anything but an explicit `false` means ON
 *  (older servers don't know the key). */
export function cacheSentChime(on: boolean | null | undefined): void {
  try {
    localStorage.setItem(KEY, on === false ? '0' : '1')
  } catch {
    /* private mode: the default (on) applies */
  }
  listeners.forEach(fn => fn())
}

function subscribe(fn: () => void): () => void {
  listeners.add(fn)
  return () => { listeners.delete(fn) }
}

export function useSentChime(): boolean {
  return useSyncExternalStore(subscribe, sentChimeSetting, () => true)
}

/* ------------------------------ playback ------------------------------- */

type Ctx = AudioContext
let bytes: Promise<ArrayBuffer> | null = null
const decoded = new WeakMap<Ctx, Promise<AudioBuffer>>()
let ownCtx: Ctx | null = null
let el: HTMLAudioElement | null = null

function fetchBytes(): Promise<ArrayBuffer> {
  if (!bytes) {
    bytes = fetch(SENT_SRC)
      .then(r => {
        if (!r.ok) throw new Error(`sent.wav ${r.status}`)
        return r.arrayBuffer()
      })
      .catch(e => {
        bytes = null // let the next send try again
        throw e
      })
  }
  return bytes
}

function bufferFor(ctx: Ctx): Promise<AudioBuffer> {
  let p = decoded.get(ctx)
  if (!p) {
    // decodeAudioData detaches its argument: always hand it a copy.
    p = fetchBytes().then(b => ctx.decodeAudioData(b.slice(0)))
    p.catch(() => decoded.delete(ctx))
    decoded.set(ctx, p)
  }
  return p
}

function chimeElement(): HTMLAudioElement | null {
  if (el) return el
  if (typeof Audio === 'undefined') return null
  el = new Audio(SENT_SRC)
  el.preload = 'auto'
  return el
}

/**
 * Call INSIDE a user gesture (the hands-free Start tap, the mic tap): unlocks
 * this module's own context and element so a later send — an auto-send from
 * a timer, nowhere near a gesture — can still sound. Cheap and idempotent.
 */
export function primeSentChime(opts: { context?: boolean; element?: boolean } = {}): void {
  const { context = true, element = true } = opts
  void fetchBytes().catch(() => {})
  if (context) {
    try {
    const AC = (globalThis as unknown as { AudioContext?: typeof AudioContext; webkitAudioContext?: typeof AudioContext })
    const Ctor = AC.AudioContext ?? AC.webkitAudioContext
    if (!ownCtx && Ctor) ownCtx = new Ctor()
    const c = ownCtx
    if (c) {
      // Resumed INSIDE the tap = unlocked for good; parked (suspended) right
      // after so an idle running context never holds the iOS audio session.
      void Promise.resolve(c.state === 'running' ? undefined : c.resume?.())
        .then(() => c.suspend?.())
        .catch(() => {})
      void bufferFor(c).catch(() => {})
    }
  } catch {
    ownCtx = null
  }
  }
  // Hands-free passes element:false — its TTS element is being unlocked in
  // the same tap, and a second media element must not race it for iOS's one
  // media session; it has its own running mic context for the chime.
  const a = element ? chimeElement() : null
  if (a) {
    // A muted play inside the tap marks the element user-activated on iOS.
    a.muted = true
    const p = a.play()
    const unmute = () => {
      a.pause()
      a.currentTime = 0
      a.muted = false
    }
    if (p && typeof p.then === 'function') p.then(unmute, unmute)
    else unmute()
  }
}

export type ChimeResult = 'off' | 'webaudio' | 'element' | 'failed'

/**
 * Play the chime for a message that just went. `ctx` is a context the caller
 * already has running (hands-free's mic context); otherwise this module's own
 * primed one, then the dedicated element. Never the TTS element.
 * `onReport` gets the outcome (the provider logs it to the voice recorder).
 */
export async function playSentChime(opts: {
  ctx?: Ctx | null
  onReport?: (r: ChimeResult, detail?: string) => void
} = {}): Promise<ChimeResult> {
  const report = (r: ChimeResult, d?: string) => {
    opts.onReport?.(r, d)
    return r
  }
  if (!sentChimeSetting()) return report('off')
  for (const ctx of [opts.ctx ?? null, ownCtx]) {
    if (!ctx) continue
    const own = ctx === ownCtx && ctx !== opts.ctx
    // Someone else's context is used only as found; our own parked one is
    // woken (it was unlocked by the priming tap) and parked again after.
    if (!own && ctx.state !== 'running') continue
    try {
      if (own && ctx.state !== 'running') await ctx.resume()
      if (ctx.state !== 'running') continue
      const buf = await bufferFor(ctx)
      if (ctx.state !== 'running') continue
      const src = ctx.createBufferSource()
      src.buffer = buf
      src.connect(ctx.destination)
      if (own) src.onended = () => { if (ctx === ownCtx) void ctx.suspend?.().catch(() => {}) }
      src.start()
      return report('webaudio')
    } catch {
      /* try the next path */
    }
  }
  const a = chimeElement()
  if (!a) return report('failed', 'no_audio')
  try {
    a.muted = false
    a.currentTime = 0
    await a.play()
    return report('element')
  } catch (e) {
    return report('failed', (e as Error)?.name ?? 'error')
  }
}

/** Tests only: forget cached contexts/elements/bytes. */
export function _resetSentChimeForTests(): void {
  bytes = null
  ownCtx = null
  el = null
}
