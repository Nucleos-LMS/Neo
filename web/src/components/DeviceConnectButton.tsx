import { useState } from 'react'
import { DeviceMobile, ArrowSquareOut, CheckCircle, WarningCircle } from '@phosphor-icons/react'
import { captureConnection, PLATFORM_PRESETS } from '../native/captureConnection'
import { AccentButton } from './ui'

/**
 * Connect button for the browser-session connectors (LinkedIn / X / Facebook),
 * which have no API — auth is a logged-in browser session. There are two ways
 * to get that session, and the right one depends on the surface:
 *
 *  - NATIVE app (Capacitor): "Connect on this device" opens an on-device
 *    WebView. The user signs in on their OWN device, connection and password
 *    manager. Some sites keep asking to "verify again" in the server-side
 *    streamed browser. Cookies are harvested locally
 *    and POSTed to /api/browser-capture; the response's `ip_bound` tells us
 *    whether the session survives server replay.
 *  - PLAIN WEB (no app): fall back to the existing server-side streamed browser
 *    (`startRoute` → /browser-session/{platform}), and nudge the user to
 *    install the app, since on-device capture is the reliable path.
 */

// Native shells inject window.Capacitor; isNativePlatform() is false in a
// plain browser tab / installed PWA.
function isNativeApp(): boolean {
  const cap = (window as unknown as { Capacitor?: { isNativePlatform?: () => boolean } }).Capacitor
  return !!cap?.isNativePlatform?.()
}

/** linkedin_browser → linkedin, x_browser → x, facebook_browser → facebook. */
function platformForSlug(slug: string): string | null {
  const base = slug.replace(/_browser$/, '')
  return base in PLATFORM_PRESETS ? base : null
}

type Note = { tone: 'ok' | 'warn' | 'info'; text: string } | null

export function DeviceConnectButton({
  slug,
  startRoute,
  reconnect,
}: {
  slug: string
  startRoute?: string | null
  reconnect?: boolean
}) {
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState<Note>(null)
  const platform = platformForSlug(slug)
  const native = isNativeApp()

  // Unknown platform (e.g. facebook_marketplace) — just the streamed fallback.
  if (!platform) {
    return startRoute ? (
      <AccentButton size="md" className="shrink-0" href={startRoute}>
        {reconnect ? 'Reconnect' : 'Connect'}
      </AccentButton>
    ) : null
  }

  async function connectOnDevice() {
    if (busy) return
    setBusy(true)
    setNote(null)
    try {
      const r = await captureConnection(platform!)
      if (r.status === 'cancelled') {
        setNote(null)
      } else if (r.status === 'native_unavailable') {
        // Shouldn't happen (we gated on isNativeApp) — degrade to streamed.
        setNote({ tone: 'info', text: 'Opening the streamed browser instead…' })
        if (startRoute) window.location.href = startRoute
      } else if (r.status === 'incomplete') {
        setNote({
          tone: 'warn',
          text: `Not signed in yet — still need ${r.missing.join(', ') || 'the login'}. Tap Connect and finish logging in.`,
        })
      } else if (r.status === 'error') {
        setNote({ tone: 'warn', text: r.error.message || 'Capture failed.' })
      } else {
        // ok
        setNote(
          r.ip_bound
            ? { tone: 'info', text: 'Connected. This site ties the session to your device, so Neo will run it on-device.' }
            : { tone: 'ok', text: 'Connected on this device.' },
        )
      }
    } catch (e) {
      setNote({ tone: 'warn', text: e instanceof Error ? e.message : 'Capture failed.' })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex shrink-0 flex-col items-end gap-1">
      {native ? (
        <AccentButton size="md" disabled={busy}
          onClick={connectOnDevice}>
          <DeviceMobile size={15} weight="bold" />
          {busy ? 'Connecting…' : reconnect ? 'Reconnect on this device' : 'Connect on this device'}
        </AccentButton>
      ) : (
        <>
          <AccentButton size="md" href={startRoute ?? undefined}>
            <ArrowSquareOut size={14} weight="bold" />
            {reconnect ? 'Reconnect' : 'Connect'}
          </AccentButton>
          <span className="max-w-[15rem] text-right text-2xs leading-snug text-ink-muted">
            Install the Neo app to connect on your own device — more reliable, with fewer verification steps.
          </span>
        </>
      )}
      {note && (
        <span
          className={
            'inline-flex max-w-[16rem] items-start gap-1 text-right text-2xs leading-snug ' +
            (note.tone === 'ok' ? 'text-green' : note.tone === 'warn' ? 'text-red' : 'text-ink-soft')
          }
        >
          {note.tone === 'ok' ? (
            <CheckCircle size={12} weight="fill" className="mt-0.5 shrink-0" />
          ) : note.tone === 'warn' ? (
            <WarningCircle size={12} weight="fill" className="mt-0.5 shrink-0" />
          ) : null}
          {note.text}
        </span>
      )}
    </div>
  )
}
