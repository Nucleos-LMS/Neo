/**
 * NeoNativePush: APNs registration for the iOS shell. GATED OFF (
 * Apple milestone 1).
 *
 * Why: a Capacitor WKWebView gets no Web Push, so the installed iOS app has no
 * notifications at all today. The live Web Push path (lib/push.ts,
 * neo/web/routes/push.py) is untouched; this is the native path beside it.
 *
 * Why it stays OFF: there is no APNs auth key yet (a portal-only step, Apple
 * milestone 4) and no server route that stores device tokens. Until both
 * exist, registering would prompt the user for nothing. It turns on only when
 * ALL of these hold:
 *   1. the web build sets VITE_NEO_APNS=1 (the shell loads the live PWA, so
 *      this is the switch, flipped by a normal web deploy);
 *   2. the page runs inside the native iOS shell (never the PWA, never Android);
 *   3. the native binary carries the push entitlement (NEO_IOS_PUSH=1 in
 *      scripts/ios-configure.sh), or register() fails and is logged.
 *
 * Self-contained like NeoAudioSession.ts: the plugin is reached through
 * registerPlugin('PushNotifications'), so the web bundle never imports
 * @capacitor/push-notifications (that npm package exists so `cap sync` installs
 * the native pod). Every call is a no-op off the iOS shell and never throws.
 */
import { Capacitor, registerPlugin } from '@capacitor/core'

export interface PushToken { value: string }
type Listener = { remove: () => Promise<void> }

export interface NativePushPlugin {
  checkPermissions(): Promise<{ receive: string }>
  requestPermissions(): Promise<{ receive: string }>
  register(): Promise<void>
  addListener(ev: 'registration', fn: (t: PushToken) => void): Promise<Listener>
  addListener(ev: 'registrationError', fn: (e: { error: string }) => void): Promise<Listener>
}

export type PushEnv = {
  flag: string | undefined
  platform: string
  plugin: NativePushPlugin | null
  /** Receives the APNs device token. Milestone 4 posts it to the server. */
  onToken?: (token: string) => void
  log?: (ev: string, data: Record<string, unknown>) => void
}

/** Whether native APNs registration may run at all. Pure, for tests. */
export function nativePushEnabled(flag: string | undefined, platform: string): boolean {
  return flag === '1' && platform === 'ios'
}

export type PushResult = 'off' | 'denied' | 'requested' | 'error'

/** Ask for permission and register with APNs, if (and only if) enabled. */
export async function registerNativePush(env: PushEnv): Promise<PushResult> {
  const log = env.log ?? (() => {})
  if (!nativePushEnabled(env.flag, env.platform) || !env.plugin) return 'off'
  const p = env.plugin
  try {
    await p.addListener('registration', (t) => {
      log('native_push', { op: 'token', len: t.value.length })
      env.onToken?.(t.value)
    })
    await p.addListener('registrationError', (e) => log('native_push', { op: 'error', error: e.error }))
    let perm = await p.checkPermissions()
    if (perm.receive === 'prompt' || perm.receive === 'prompt-with-rationale') {
      perm = await p.requestPermissions()
    }
    if (perm.receive !== 'granted') return 'denied'
    await p.register()
    return 'requested'
  } catch (e) {
    log('native_push', { op: 'register', error: String((e as Error)?.message ?? e) })
    return 'error'
  }
}

/** The app's call site: real env, real plugin, inert unless VITE_NEO_APNS=1. */
export function initNativePush(onToken?: (token: string) => void): Promise<PushResult> {
  const platform = Capacitor.getPlatform()
  const flag = (import.meta.env.VITE_NEO_APNS as string | undefined)
  const plugin = nativePushEnabled(flag, platform)
    ? registerPlugin<NativePushPlugin>('PushNotifications')
    : null
  return registerNativePush({ flag, platform, plugin, onToken })
}
