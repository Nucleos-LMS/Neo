import { useSyncExternalStore } from 'react'
import type { HandsFreeState } from './handsFree'

/**
 * VOICE MEDIA HOOKS. Tells the server when Neo
 * starts speaking, stops speaking, or hears the person start talking, so an
 * app the person connected and subscribed (an app action with `on: [...]`
 * plus the `voice_events` permission; neo/domain/voice_hooks.py) can react,
 * e.g. lower music while Neo talks. Nothing here knows any app.
 *
 * Per-user setting `voice_media_hooks`, default OFF, mirrored into
 * localStorage like lib/dictationAutoSend so the player knows before
 * /api/settings answers. Off = nothing is ever sent.
 *
 * LATENCY: every call here is synchronous and O(1); the POST is fire-and-
 * forget (never awaited, aborted after SEND_TIMEOUT_MS, errors swallowed).
 * Speech is never delayed by a hook.
 */
export type VoiceEvent = 'speak_start' | 'speak_end' | 'user_speech_start'

const KEY = 'echo.voiceMediaHooks.v1'
const listeners = new Set<() => void>()

export function voiceMediaHooksSetting(): boolean {
  try {
    return localStorage.getItem(KEY) === '1'
  } catch {
    return false
  }
}

export function cacheVoiceMediaHooks(on: boolean | null | undefined): void {
  try {
    localStorage.setItem(KEY, on === true ? '1' : '0')
  } catch {
    /* private mode: the default (off) applies */
  }
  listeners.forEach(fn => fn())
}

function subscribe(fn: () => void): () => void {
  listeners.add(fn)
  return () => { listeners.delete(fn) }
}

/** Live: re-renders when Settings flips it. */
export function useVoiceMediaHooks(): boolean {
  return useSyncExternalStore(subscribe, voiceMediaHooksSetting, () => false)
}

/** A queued next reply / next paragraph within this window cancels the end,
 *  so music doesn't flap back on between two replies. */
export const END_DEBOUNCE_MS = 700
/** The person spoke but Neo never answered (a dropped utterance): restore
 *  after this long rather than leave the music down forever. */
export const USER_HOLD_MS = 30_000
export const SEND_TIMEOUT_MS = 1500

const SPEAKING: ReadonlySet<HandsFreeState> = new Set<HandsFreeState>(['starting', 'speaking'])

type Sender = (event: VoiceEvent) => void

function defaultSend(event: VoiceEvent): void {
  try {
    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null
    const timer = ctrl ? setTimeout(() => ctrl.abort(), SEND_TIMEOUT_MS) : null
    void fetch('/api/voice/events', {
      method: 'POST',
      credentials: 'include',
      keepalive: true,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ event }),
      signal: ctrl?.signal,
    })
      .catch(() => {})
      .finally(() => { if (timer) clearTimeout(timer) })
  } catch {
    /* a hook must never break the player */
  }
}

let send: Sender = defaultSend
// A start-type event went out and its end has not: there is something to
// restore. An end is only ever sent while this is true, and a second start
// in a row is not sent.
let held = false
let endTimer: ReturnType<typeof setTimeout> | null = null

function clearEnd(): void {
  if (endTimer != null) {
    clearTimeout(endTimer)
    endTimer = null
  }
}

function emit(event: VoiceEvent): void {
  if (!voiceMediaHooksSetting()) return
  send(event)
}

function start(event: VoiceEvent): void {
  clearEnd()
  if (!voiceMediaHooksSetting()) return
  if (held && event === 'speak_start') return
  held = true
  emit(event)
}

function end(after: number): void {
  clearEnd()
  if (!held) return
  const fire = () => {
    endTimer = null
    if (!held) return
    held = false
    emit('speak_end')
  }
  if (after <= 0) fire()
  else endTimer = setTimeout(fire, after)
}

/** Called from the hands-free player's ONE state setter. */
export function voiceStateChanged(prev: HandsFreeState, next: HandsFreeState): void {
  const was = SPEAKING.has(prev)
  const is = SPEAKING.has(next)
  if (!was && is) start('speak_start')
  else if (next === 'off') end(0)
  else if (was && !is) end(END_DEBOUNCE_MS)
}

/** The first speech of an utterance, or a barge-in (call AFTER the barge's
 *  own state change, so it cancels the end that change scheduled). */
export function voiceUserSpeech(): void {
  if (!voiceMediaHooksSetting()) return
  const wasHeld = held
  clearEnd()
  held = true
  if (!wasHeld) emit('user_speech_start')
  // Neo's reply (speak_start) clears this; a dropped utterance restores.
  endTimer = setTimeout(() => { endTimer = null; if (held) { held = false; emit('speak_end') } }, USER_HOLD_MS)
}

/** Tests only. */
export function _setSenderForTest(fn: Sender | null): void {
  send = fn ?? defaultSend
  held = false
  clearEnd()
}
