/**
 * captureConnection — reusable client helper that drives the native
 * NeoBrowserCapture flow and hands the harvested cookies to the Neo server.
 *
 * Flow:
 *   1. Open the native capture WebView at the site's login page (user logs in
 *      with their own IP + password manager).
 *   2. On Done, POST the harvested cookies to
 *      `POST /api/browser-capture/{platform}` with body `{ cookies: [...] }`.
 *   3. Return a normalized result the caller can surface (ip_bound / missing).
 *
 * This is intentionally NOT wired into any page yet — it's a standalone,
 * typed function. Callers should catch `NativeOnlyError` (or check
 * `result.status === 'native_unavailable'`) and fall back to the existing
 * server-side streamed-browser capture when running in the plain PWA.
 */
import {
  NeoBrowserCapture,
  NativeOnlyError,
  type CapturedCookie,
} from './NeoBrowserCapture'

/** Per-platform capture presets. loginUrl opens the sheet; warmUrl is
 *  navigated post-login to force the durable authenticated cookies to set. */
export interface PlatformPreset {
  platform: string
  loginUrl: string
  warmUrl: string
  doneHostHint?: string
}

export const PLATFORM_PRESETS: Record<string, PlatformPreset> = {
  linkedin: {
    platform: 'linkedin',
    loginUrl: 'https://www.linkedin.com/login',
    warmUrl: 'https://www.linkedin.com/feed/',
    doneHostHint: 'www.linkedin.com',
  },
  x: {
    platform: 'x',
    loginUrl: 'https://x.com/i/flow/login',
    warmUrl: 'https://x.com/home',
    doneHostHint: 'x.com',
  },
  facebook: {
    platform: 'facebook',
    loginUrl: 'https://www.facebook.com/login',
    warmUrl: 'https://www.facebook.com/',
    doneHostHint: 'www.facebook.com',
  },
}

/** Server response for POST /api/browser-capture/{platform}. */
export interface BrowserCaptureServerResponse {
  ok: boolean
  /** Echoed platform slug (present on success). */
  platform?: string
  /** Names of the cookies the server persisted. */
  saved: string[]
  /** True when the server bound the session to the capturing IP. */
  ip_bound: boolean
  /** Expected-but-absent cookies (e.g. the HttpOnly auth cookie), if any. */
  missing?: string[]
}

export type CaptureConnectionResult =
  | {
      // The user tapped Done before the login finished — the server got a
      // partial cookie set. `missing` names the auth cookies still needed so
      // the caller can say "not signed in yet, finish and retry" rather than
      // treating it as a hard failure.
      status: 'incomplete'
      missing: string[]
    }
  | {
      status: 'ok'
      cookies: CapturedCookie[]
      saved: string[]
      ip_bound: boolean
      missing: string[]
    }
  | { status: 'cancelled' }
  | { status: 'native_unavailable'; error: Error }
  | { status: 'error'; error: Error }

/**
 * Run the full capture → upload round-trip for one platform.
 *
 * @param platform  one of the keys in PLATFORM_PRESETS ('linkedin' | 'x' |
 *                  'facebook'), or a custom preset via `presetOverride`.
 */
export async function captureConnection(
  platform: string,
  presetOverride?: PlatformPreset,
): Promise<CaptureConnectionResult> {
  const preset = presetOverride ?? PLATFORM_PRESETS[platform]
  if (!preset) {
    return {
      status: 'error',
      error: new Error(`Unknown capture platform: ${platform}`),
    }
  }

  // The server saves a sign-in only for the app it was started for, so it has to
  // know when that was. If this fails, the upload below says what to do.
  try {
    await fetch(
      `/api/browser-capture/${encodeURIComponent(preset.platform)}/begin`,
      { method: 'POST', credentials: 'include' },
    )
  } catch {
    /* told at the upload */
  }

  // 1. Native capture.
  let cookies: CapturedCookie[]
  try {
    const res = await NeoBrowserCapture.openCapture({
      platform: preset.platform,
      loginUrl: preset.loginUrl,
      warmUrl: preset.warmUrl,
      doneHostHint: preset.doneHostHint,
    })
    if (res.cancelled) return { status: 'cancelled' }
    cookies = res.cookies
  } catch (err) {
    if (err instanceof NativeOnlyError) {
      return { status: 'native_unavailable', error: err }
    }
    return {
      status: 'error',
      error: err instanceof Error ? err : new Error(String(err)),
    }
  }

  // 2. Upload to the server.
  try {
    const server = await postCookies(preset.platform, cookies)
    // 422 incomplete-login: partial cookie set, not a failure — the user
    // needs to finish signing in. Surfaced as its own status so the caller
    // can prompt "not done yet" and reopen capture.
    if (server.ok === false && Array.isArray(server.missing)) {
      return { status: 'incomplete', missing: server.missing }
    }
    return {
      status: 'ok',
      cookies,
      saved: server.saved ?? [],
      ip_bound: Boolean(server.ip_bound),
      missing: server.missing ?? [],
    }
  } catch (err) {
    return {
      status: 'error',
      error: err instanceof Error ? err : new Error(String(err)),
    }
  }
}

/** POST harvested cookies to the Neo server. Same-origin, session-cookie
 *  authed — mirrors the convention in src/lib/api.ts. */
async function postCookies(
  platform: string,
  cookies: CapturedCookie[],
): Promise<BrowserCaptureServerResponse> {
  const res = await fetch(
    `/api/browser-capture/${encodeURIComponent(platform)}`,
    {
      method: 'POST',
      credentials: 'include',
      headers: {
        Accept: 'application/json',
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ cookies }),
    },
  )
  // 422 = incomplete login (structured, expected): return its body so the
  // caller can read `missing`. Everything else non-2xx is a real error.
  if (res.status === 422) {
    try {
      return (await res.json()) as BrowserCaptureServerResponse
    } catch {
      return { ok: false, platform, saved: [], ip_bound: false, missing: [] }
    }
  }
  if (!res.ok) {
    let detail = ''
    try {
      const body = (await res.json()) as { detail?: string; error?: string }
      detail = body.detail || body.error || ''
    } catch {
      /* non-JSON error body */
    }
    throw new Error(
      detail || `browser-capture upload failed (${res.status})`,
    )
  }
  return (await res.json()) as BrowserCaptureServerResponse
}
