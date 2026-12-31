/**
 * NeoBrowserCapture — custom Capacitor plugin (JS/TS bridge + web no-op stub).
 *
 * NOTE ON DUPLICATION: this file is intentionally self-contained and is the
 * copy the WEB bundle imports (via captureConnection.ts / DeviceConnectButton).
 * The NATIVE build gets its plugin from the local Capacitor package
 * `echo-browser-capture` (../../native-plugin), whose `src/index.ts` is an
 * exact functional mirror of this file. They are kept in lockstep on purpose:
 * the app never imports the package into the web graph, which guarantees the
 * web `dist` stays byte-for-byte unaffected by the native packaging, while
 * `npx cap sync` still discovers and auto-wires the native halves from the
 * package (it reads the package's `capacitor` field + ios/ + android/, NOT the
 * app's JS import graph). If you change the interface here, mirror it in
 * native-plugin/src/index.ts. See ../../BUILD.md.
 *
 * Purpose: host an on-device native WebView where the user logs into a site
 * (LinkedIn / X / Facebook) on THEIR OWN device, connection and password
 * manager, then harvest the resulting session cookies (including HttpOnly
 * auth cookies like li_at / auth_token / xs) and hand them to the Neo
 * server, because these sites often do not complete a sign-in that starts in a
 * browser on the server.
 *
 * On the plain PWA (no native runtime) the web stub below rejects with a
 * clear "native-only" error so callers can fall back to the existing
 * server-side streamed-browser capture flow.
 */
import { registerPlugin } from '@capacitor/core'

/** A single cookie harvested from the capture WebView's cookie store. */
export interface CapturedCookie {
  name: string
  value: string
  domain: string
  path?: string
}

export interface OpenCaptureOptions {
  /** Logical site key, e.g. 'linkedin' | 'x' | 'facebook'. Forwarded to the
   *  server so it knows which credential slot the cookies belong to. */
  platform: string
  /** URL the capture WebView opens at — the site's login page. */
  loginUrl: string
  /** URL to navigate to AFTER login looks complete, to force the site to set
   *  its full authenticated cookie set (some sites only mint the durable
   *  session cookies once you hit an app/home page, not on the login POST). */
  warmUrl: string
  /** Optional hostname hint: when the WebView lands on this host we can show a
   *  subtle "looks like you're in — tap Done" nudge. Cookie harvest is still
   *  user-driven via the Done button; this is only a UX affordance. */
  doneHostHint?: string
}

export interface OpenCaptureResult {
  /** All cookies for the site's registrable domain, HttpOnly included on iOS.
   *  Empty when cancelled. See BUILD.md for the Android HttpOnly caveat. */
  cookies: CapturedCookie[]
  /** True when the user dismissed the capture sheet without tapping Done. */
  cancelled: boolean
}

export interface NeoBrowserCapturePlugin {
  /**
   * Present a modal native in-app browser at `loginUrl` with a "Done / I'm
   * logged in" bar. The user logs in manually; on Done the plugin reads every
   * cookie for the site domain and resolves. On cancel it resolves with
   * `{ cookies: [], cancelled: true }`.
   */
  openCapture(options: OpenCaptureOptions): Promise<OpenCaptureResult>
}

/**
 * Error thrown by the web stub. Callers can `instanceof`-check this (or read
 * `.code === 'NATIVE_ONLY'`) to decide to fall back to the server-side flow.
 */
export class NativeOnlyError extends Error {
  readonly code = 'NATIVE_ONLY'
  constructor() {
    super(
      'NeoBrowserCapture.openCapture is only available inside the native ' +
        'Neo app (iOS/Android). In the browser PWA, fall back to the ' +
        'server-side streamed-browser capture flow.',
    )
    this.name = 'NativeOnlyError'
  }
}

/** Web (plain PWA) implementation: no native WebView / cookie store here. */
class NeoBrowserCaptureWeb implements NeoBrowserCapturePlugin {
  // eslint-disable-next-line @typescript-eslint/no-unused-vars -- stub: options unused, param kept for interface parity
  async openCapture(_options: OpenCaptureOptions): Promise<OpenCaptureResult> {
    throw new NativeOnlyError()
  }
}

/**
 * The bridge. On iOS/Android this resolves to the native implementation
 * registered under the identifier "NeoBrowserCapture"; on the web it uses
 * the stub above.
 */
export const NeoBrowserCapture = registerPlugin<NeoBrowserCapturePlugin>(
  // Native registration name: shipped iOS/Android builds register
  // 'EchoBrowserCapture'; it changes only with a new native build.
  'EchoBrowserCapture',
  {
    web: () => new NeoBrowserCaptureWeb(),
  },
)
