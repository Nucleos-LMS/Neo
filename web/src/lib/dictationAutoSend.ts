import { useSyncExternalStore } from 'react'

/**
 * AUTO-SEND IN MIC MODE (Avery: "make a setting to allow
 * auto send on the mic mode too, because auto send is sick and I want to turn
 * that on for mine").
 *
 * Hands-free already sends after a silence countdown (the ring around Send,
 * lib/autoSendCountdown). This is the same countdown for a plain composer
 * dictation — the mic button, not hands-free — once the take ENDS. Per-user
 * setting `dictation_auto_send`, default OFF, stored with the person's other
 * settings (PATCH /api/settings) and mirrored here into localStorage, like
 * lib/threadAlerts and lib/money, so the composer knows before /api/settings
 * answers and a flip in Settings reaches an open composer immediately.
 *
 * It never applies to the task-search mic: search never sends.
 */
const KEY = 'echo.dictationAutoSend.v1'
const listeners = new Set<() => void>()

export function dictationAutoSendSetting(): boolean {
  try {
    return localStorage.getItem(KEY) === '1'
  } catch {
    return false
  }
}

export function cacheDictationAutoSend(on: boolean | null | undefined): void {
  const next = on === true
  try {
    localStorage.setItem(KEY, next ? '1' : '0')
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
export function useDictationAutoSend(): boolean {
  return useSyncExternalStore(subscribe, dictationAutoSendSetting, () => false)
}

/** Should a just-ended dictation take arm the auto-send countdown? */
export function shouldArmDictationAutoSend(s: {
  setting: boolean
  handsFree: boolean
  submitting: boolean
  text: string
}): boolean {
  return s.setting && !s.handsFree && !s.submitting && !!s.text.trim()
}

/**
 * KEEP LISTENING AFTER AUTO-SEND (Avery: "if auto-send
 * is chosen, then it'll keep listening. Kind of like the hands-free mode, but
 * only for listening, not playing back"). Per-user `dictation_keep_listening`,
 * default OFF. It only counts while `dictation_auto_send` is ALSO on: turning
 * auto-send off keeps the stored value but makes it inert. Never any TTS.
 */
const KEEP_KEY = 'echo.dictationKeepListening.v1'

export function dictationKeepListeningSetting(): boolean {
  try {
    return localStorage.getItem(KEEP_KEY) === '1'
  } catch {
    return false
  }
}

export function cacheDictationKeepListening(on: boolean | null | undefined): void {
  try {
    localStorage.setItem(KEEP_KEY, on === true ? '1' : '0')
  } catch {
    /* private mode: the default (off) applies */
  }
  listeners.forEach(fn => fn())
}

/** Live: re-renders when Settings flips it. The RAW stored value. */
export function useDictationKeepListening(): boolean {
  return useSyncExternalStore(subscribe, dictationKeepListeningSetting, () => false)
}

/** Does the keep-listening loop apply? Both settings on, and never in
 *  hands-free (hands-free wins the mic). */
export function keepListeningApplies(s: {
  autoSend: boolean
  keepListening: boolean
  handsFree: boolean
}): boolean {
  return s.autoSend && s.keepListening && !s.handsFree
}
