/**
 * Best-effort Web Push wiring for the Neo SPA.
 *
 * The whole module is defensive: every entry point feature-detects and
 * swallows failures, so a browser without push support (or a backend without
 * VAPID keys) simply never shows the "turn on notifications" affordance and
 * never throws.
 *
 * Flow:
 *   1. `pushSupported()` — Notification + serviceWorker + PushManager present.
 *   2. `getPushState()` — asks the backend whether push is enabled (VAPID keys
 *      present) and whether this browser is already subscribed. Callers offer
 *      the Enable button only when supported && enabled && !subscribed.
 *   3. `enablePush()` — MUST be called from an explicit user gesture: requests
 *      Notification permission, subscribes via PushManager with the server's
 *      VAPID applicationServerKey, and POSTs the subscription to the backend.
 *
 * The service worker itself is registered in `main.tsx` (GET /sw.js at the
 * origin root, whole-origin scope) — we reuse `navigator.serviceWorker.ready`
 * here rather than re-registering.
 */
import { getPushPubKey, subscribePush } from './api'

/** True when the browser has the three APIs a push subscription needs. */
export function pushSupported(): boolean {
  return (
    typeof window !== 'undefined' &&
    'Notification' in window &&
    'serviceWorker' in navigator &&
    'PushManager' in window
  )
}

export type PushState = {
  /** Browser can do push at all. */
  supported: boolean
  /** Backend has VAPID keys configured (GET /api/push/pubkey enabled). */
  enabled: boolean
  /** This browser already has an active PushSubscription. */
  subscribed: boolean
  /** Current Notification permission ('granted' | 'denied' | 'default'). */
  permission: NotificationPermission | 'unsupported'
  /** The server VAPID public key, when enabled. */
  publicKey?: string
}

/** VAPID public keys arrive base64url-encoded; PushManager wants a Uint8Array. */
function urlBase64ToUint8Array(base64: string): Uint8Array {
  const padding = '='.repeat((4 - (base64.length % 4)) % 4)
  const b64 = (base64 + padding).replace(/-/g, '+').replace(/_/g, '/')
  const raw = atob(b64)
  const out = new Uint8Array(raw.length)
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i)
  return out
}

/** Resolve the current push state without prompting or subscribing. */
export async function getPushState(signal?: AbortSignal): Promise<PushState> {
  const supported = pushSupported()
  const permission: PushState['permission'] = supported
    ? Notification.permission
    : 'unsupported'
  if (!supported) {
    return { supported: false, enabled: false, subscribed: false, permission }
  }
  let enabled = false
  let publicKey: string | undefined
  try {
    const res = await getPushPubKey(signal)
    enabled = !!res.enabled && !!res.publicKey
    publicKey = res.publicKey
  } catch {
    enabled = false
  }
  let subscribed = false
  try {
    const reg = await navigator.serviceWorker.ready
    const existing = await reg.pushManager.getSubscription()
    subscribed = !!existing
  } catch {
    subscribed = false
  }
  return { supported: true, enabled, subscribed, permission, publicKey }
}

/**
 * Request permission (if needed), subscribe, and persist to the backend.
 * MUST be triggered from a user gesture (click). Returns true on success.
 * Any failure resolves to false — never throws.
 */
/** Why the last enablePush() failed, kept on this device so Settings can
 *  say it instead of a Grant button that silently does nothing (Avery:
 *  Chrome said granted, the subscription never existed). */
const PUSH_ERROR_KEY = 'neo-push-last-error'

export function getLastPushError(): string | null {
  try {
    return localStorage.getItem(PUSH_ERROR_KEY)
  } catch {
    return null
  }
}

function setLastPushError(v: string | null) {
  try {
    if (v == null) localStorage.removeItem(PUSH_ERROR_KEY)
    else localStorage.setItem(PUSH_ERROR_KEY, v.slice(0, 200))
  } catch { /* private mode */ }
}

export async function enablePush(publicKey?: string): Promise<boolean> {
  let step = 'setup'
  try {
    if (!pushSupported()) return false

    // Resolve the VAPID key if the caller didn't pass one.
    let key = publicKey
    if (!key) {
      const res = await getPushPubKey()
      if (!res.enabled || !res.publicKey) return false
      key = res.publicKey
    }

    step = 'permission'
    const permission = await Notification.requestPermission()
    if (permission !== 'granted') return false

    step = 'subscribe'
    const reg = await navigator.serviceWorker.ready
    const existing = await reg.pushManager.getSubscription()
    const sub =
      existing ??
      (await reg.pushManager.subscribe({
        userVisibleOnly: true,
        // Cast: lib.dom types applicationServerKey as BufferSource over a
        // strict ArrayBuffer; our Uint8Array is a valid BufferSource at runtime.
        applicationServerKey: urlBase64ToUint8Array(key) as BufferSource,
      }))
    if (!sub) return false

    step = 'save'
    await subscribePush(sub.toJSON())
    setLastPushError(null)
    return true
  } catch (e) {
    const err = e as { name?: string; message?: string } | null
    setLastPushError(`${step}: ${err?.name || 'Error'}${err?.message ? ` (${err.message})` : ''}`)
    return false
  }
}
