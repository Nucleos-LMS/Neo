import { useEffect, useRef, useState } from 'react'
import { RemoteControlBar, resolveRuntime, useRuntimeDevices, DESKTOP_SETUP_HREF } from './RemoteControlBar'
import {
  currentThreadNumber,
  openBrowserPane,
  openPaneWindow,
  paneWindowUrl,
  parseSigninStream,
} from '../../lib/browserPane'
import {
  PlugsConnected,
  Plugs,
  ArrowClockwise,
  ArrowsClockwise,
  WarningCircle,
  CheckCircle,
  CircleNotch,
  ArrowSquareOut,
} from '@phosphor-icons/react'
import {
  getIntegrationStatus,
  type ConnectMethod,
  refreshIntegration,
  disconnectIntegration,
  setConnectionRuntime,
} from '../../lib/api'
import { googleConnectRoute, withLoginHint } from '../../lib/connectSheet'

/**
 * Connect / Reconnect card. Neo emits a [CONNECT_CARD] whenever the next step
 * is the user authorizing an integration in their browser — either a
 * FIRST-TIME connect (mode:"connect" — calm blue) or a broken-auth reconnect
 * (default — amber warning).
 *
 * The card is a FULL connection control, not a dead-end status badge: once the
 * live check comes back it offers the integration's real action set —
 * Reauthorize (re-run OAuth consent, e.g. to add a scope), Refresh (renew the
 * token via its refresh token), and Disconnect (move the token aside,
 * recoverable). WHICH of those appear depends on the integration: the backend
 * projects an `actions` list per connector (Slack has connect+disconnect but no
 * refresh; a short-lived OAuth like ms_graph has refresh too), and the card
 * mirrors it. This is what lets a *connected* integration still be
 * reauthorized — the exact case where Slack was already connected read-only but
 * needed re-consent to add chat:write.
 *
 * The OAuth flow opens in a POPUP (the app — a PWA — stays put and the
 * browser can offer saved credentials). The finish page postMessages
 * 'echo-connect-done' and closes itself; the card also re-checks when the
 * popup closes, and checks once on mount — so it shows LIVE state.
 */

// Re-exported: the device picker now lives in RemoteControlBar (shared with
// the thread's browser pane).
export { DESKTOP_SETUP_HREF }

function str(v: unknown): string {
  return typeof v === 'string' ? v : ''
}

type ConnState = 'unknown' | 'waiting' | 'connected' | 'disconnected'
type Busy = null | 'refresh' | 'disconnect'

const pillBase =
  'inline-flex items-center gap-1.5 rounded-pill px-3 py-1.5 text-2xs font-medium ' +
  'uppercase tracking-wide transition-colors focus:outline-none focus-visible:ring-2 ' +
  'disabled:opacity-60'

export function ConnectCard({ meta }: { meta?: Record<string, unknown> }) {
  const m = meta ?? {}
  const name = str(m.display_name) || str(m.provider) || 'a connection'
  const reason = str(m.reason)
  const slug = str(m.slug)
  const fresh = str(m.mode) === 'connect'
  const verb = fresh ? 'Connect' : 'Reconnect'

  const [conn, setConn] = useState<ConnState>('unknown')
  const [actions, setActions] = useState<string[]>([])
  // The address the CARD is for. The live status's identity is whichever
  // account is connected now -- for a member adding a SECOND Google account
  // that is the wrong one to hint, so it never replaces a named address.
  const named = str(m.account)
  const [account, setAccount] = useState<string>(named)
  // A Gmail / Google card goes straight to Google's account picker, never to
  // the generic "add a new app" page.
  const googleRoute = googleConnectRoute(slug, str(m.provider))
  const [startRoute, setStartRoute] = useState<string>(
    str(m.start_route) || googleRoute || '/app/integrations',
  )
  // THE SAME DEAD BUTTON, SECOND SURFACE. A card is keyed on ONE
  // slug, so a card for a connector whose workspace client was never
  // provisioned used to render a live Connect that could only 503. The status
  // probe now hands back WHY it's blocked and WHICH method on the same app
  // does work, so the card offers the fork instead of the wall.
  const [blocked, setBlocked] = useState<string>('')
  const [alt, setAlt] = useState<ConnectMethod | null>(null)
  const [busy, setBusy] = useState<Busy>(null)
  const [confirmDc, setConfirmDc] = useState(false)
  const [note, setNote] = useState<string>('')
  const [link, setLink] = useState('')
  const [dcNote, setDcNote] = useState('')
  const popupRef = useRef<Window | null>(null)

  const check = async () => {
    if (!slug) return
    try {
      const r = await getIntegrationStatus(slug)
      // Connected, but as a DIFFERENT address than the card names: this card
      // is for adding that one, so it is not done yet.
      const addrs = (r.accounts || []).map(a => (a.address || '').toLowerCase())
      const otherAccount = !!named && named.includes('@') && addrs.length > 0
        && !addrs.includes(named.toLowerCase())
      setConn(r.connected && !otherAccount ? 'connected' : 'disconnected')
      if (Array.isArray(r.actions)) setActions(r.actions)
      setDcNote(r.disconnect_note || '')
      if (r.identity && !named) setAccount(r.identity)
      if (r.start_route) setStartRoute(r.start_route)
      setBlocked(r.blocked_reason || '')
      setAlt(r.alternative || null)
      // Prefer a route that can actually run. A blocked slug's own
      // start_route is the 503.
      if (r.blocked_reason && r.alternative?.start_route) {
        setStartRoute(r.alternative.start_route)
      }
    } catch {
      // Unknown slug (404): a Google card still has its picker route.
      if (googleRoute && !str(m.start_route)) setStartRoute(googleRoute)
    }
  }

  // Live state on mount (an already-completed connect renders ✓, not a
  // stale Connect button) + finish-page postMessage + popup-close fallback.
  useEffect(() => {
    void check()
    const onMsg = (e: MessageEvent) => {
      const d = e.data as { type?: string; slug?: string } | null
      if (e.origin === window.location.origin && d?.type === 'echo-connect-done') {
        void check()
      }
    }
    window.addEventListener('message', onMsg)
    const iv = window.setInterval(() => {
      if (popupRef.current && popupRef.current.closed) {
        popupRef.current = null
        setConn(c => (c === 'waiting' ? 'unknown' : c))
        void check()
      }
    }, 800)
    return () => {
      window.removeEventListener('message', onMsg)
      window.clearInterval(iv)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug])

  // Browser-session integrations (Airbnb/LinkedIn/X logins) ALWAYS open the
  // streamed sign-in window HERE, on the device the user is chatting from —
  // the runtime picker below only chooses which Chrome backs the stream
  // (the old desktop mode popped a Chrome window on the
  // remote Mac's own screen, invisible when connecting from a phone). The
  // /open call remains as a pre-flight check that a pinned device is online.
  const bsPlatform = startRoute.startsWith('/browser-session/')
    ? startRoute.split('/').pop() || ''
    : ''

  // Runtime picker: browser-session logins can run on any
  // paired Neo desktop (the user's own connection, which Airbnb and LinkedIn
  // need) or on Neo's own cloud browser. Show every paired device with
  // live status; "auto" is resolved server-side (_device_for): this task's
  // pane device, then where you last signed in to THIS site, then your last
  // pick — and says so in the pane when it has to fall back.
  const { devices, loaded: devicesLoaded } = useRuntimeDevices(!!bsPlatform)
  // Start from this connection's REMEMBERED default rather than always
  // 'auto'. Some sites do not work from a server, so re-picking
  // a device every sign-in meant forgetting produced a confusing failure
  // instead of a clear one.
  const defaultRuntime = typeof m.default_runtime === 'string'
    ? m.default_runtime : ''
  const [rawRuntime, setRuntime] = useState(defaultRuntime || 'auto')
  // A pick made ON this card is an order; the saved default is a preference
  // the server may overrule (Auto) when that device is offline.
  const [picked, setPicked] = useState(false)
  useEffect(() => {
    if (defaultRuntime) setRuntime(defaultRuntime)
  }, [defaultRuntime])
  // What the picker shows IS what gets sent: a stale label maps to its
  // device, or to Auto — never "Auto" on screen and a dead label on the wire.
  const runtime = resolveRuntime(rawRuntime, devices, devicesLoaded)
  const openStreamPopup = (url: string, pre?: Window | null) => {
    const w = pre ?? window.open(url, 'echo-connect', 'width=600,height=760')
    if (w) {
      if (pre) w.location.href = url
      popupRef.current = w
      setConn('waiting')
      setNote('')
    } else {
      window.location.href = url // popup blocked — plain navigation
    }
  }

  // The thread this card sits in: passed to the popup so it and the side
  // pane share ONE server session (key: task + requester + platform).
  const threadTask = currentThreadNumber()
  const streamUrl = () =>
    `${startRoute}?runtime=${encodeURIComponent(runtime)}` + (threadTask ? `&task=${threadTask}` : '')
  // ONE component: the sign-in IS the browser
  // pane. Inside a thread it opens docked at the side; "Own window" (or a
  // card outside any thread) opens the SAME pane in its own window at
  // /app/browser. The legacy /browser-session page is no longer opened here.
  const where = (href: string) => {
    const s = parseSigninStream(href)
    return { runtime: s?.runtime || runtime, cs: s?.cs || '' }
  }
  const showPane = (href: string) => {
    const s = where(href)
    openBrowserPane(threadTask as number, '', { platform: bsPlatform, ...s })
  }
  const showWindow = (href: string, pre: Window | null) => {
    const s = where(href)
    const target = paneWindowUrl({ task: threadTask || 0, platform: bsPlatform, ...s })
    const w = openPaneWindow(target, 'echo-connect', pre)
    if (w) {
      popupRef.current = w
      setConn('waiting')
      setNote('')
    } else {
      window.location.href = target // popup blocked — plain navigation
    }
  }

  const openFlow = async (own = false) => {
    if (!bsPlatform) {
      // Tell Google which address this card is for, so it pre-selects that
      // account; the callback refuses a different one.
      openStreamPopup(withLoginHint(startRoute, named))
      return
    }
    setNote('')
    const docked = !!threadTask && !own
    // A separate window opens synchronously in the tap gesture (popup
    // blockers kill a window.open issued after an await), then the pinned
    // device is pre-flighted.
    const w = docked ? null : window.open('about:blank', 'echo-connect', 'width=760,height=900')
    let href = streamUrl()
    let autoNote = ''
    try {
      const r = await fetch(`/api/browser-connect/${bsPlatform}/open`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          runtime,
          ...(threadTask ? { task: threadTask } : {}),
          ...(!picked && runtime !== 'auto' && runtime !== 'vps' ? { remembered: true } : {}),
        }),
      })
      const d = (await r.json()) as {
        ok?: boolean; url?: string; error?: string; label?: string
        auto?: { label?: string; why?: string }; notices?: string[]
      }
      if (d.error === 'device_offline' || d.error === 'device_unreachable') {
        w?.close()
        setNote(`${d.label || runtime} isn't reachable right now — wake it (Neo app running), or pick another runtime.`)
        return
      }
      href = d.url || href
      // Say where Auto went and why: "Auto: <device> (why)".
      autoNote = [
        ...(d.notices || []),
        ...(d.auto?.label ? [`Auto: ${d.auto.label}${d.auto.why ? ` (${d.auto.why})` : ''}.`] : []),
      ].join(' ')
    } catch (e) {
      // Pre-flight failed: the stream itself reports what is wrong.
      console.warn('connect pre-flight failed', e)
    }
    if (docked) showPane(href)
    else showWindow(href, w)
    if (autoNote) setNote(autoNote)
  }

  const runRefresh = async () => {
    if (!slug) return
    setBusy('refresh')
    setNote('')
    try {
      const r = await refreshIntegration(slug)
      setNote(r.error ? `Refresh failed — ${r.error}` : 'Token refreshed.')
    } catch (e) {
      setNote(`Refresh failed — ${e instanceof Error ? e.message : 'try again'}`)
    } finally {
      setBusy(null)
      void check()
    }
  }

  const runDisconnect = async () => {
    if (!slug) return
    if (!confirmDc) {
      setConfirmDc(true)
      return
    }
    setConfirmDc(false)
    setBusy('disconnect')
    setNote('')
    setLink('')
    try {
      const r = await disconnectIntegration(slug)
      setNote(r.error ? `Disconnect failed — ${r.error}` : r.message || 'Disconnected.')
      setLink(r.link || '')
    } catch (e) {
      setNote(`Disconnect failed — ${e instanceof Error ? e.message : 'try again'}`)
    } finally {
      setBusy(null)
      void check()
    }
  }

  const connected = conn === 'connected'
  const waiting = conn === 'waiting'
  const disconnected = conn === 'disconnected'

  const can = (a: string) => actions.length === 0 || actions.includes(a)
  // A blocked connector with no working alternative has nothing to tap. The
  // card says who can unblock it rather than offering a button that 503s.
  const deadEnd = !!blocked && !alt?.start_route && !connected
  const showConnect = !deadEnd && (can('connect') || can('reconnect') || disconnected)
  const showRefresh = connected && can('refresh')
  const showDisconnect = connected && can('disconnect')

  // Header accent: connected → green, first-time → blue, broken-auth → amber.
  const accent = connected ? 'green' : fresh ? 'blue' : 'amber'
  const border =
    accent === 'green'
      ? 'border-green/40 bg-green-soft/40'
      : accent === 'blue'
        ? 'border-blue/40 bg-blue/[0.06]'
        : 'border-amber/40 bg-amber/[0.08]'
  const iconColor =
    accent === 'green' ? 'text-green' : accent === 'blue' ? 'text-blue' : 'text-amber'
  const footBorder =
    accent === 'green' ? 'border-green/30' : accent === 'blue' ? 'border-blue/30' : 'border-amber/30'

  const connectLabel = waiting ? 'Waiting…' : connected ? 'Reauthorize' : verb

  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label={`${connected ? name + ' connection' : verb + ' ' + name}`}
        className={'thread-card ml-12 max-w-[34rem] overflow-hidden rounded-card border shadow-soft ' + border}
      >
        <div className="flex items-start gap-3 px-4 py-3">
          <span className={'mt-0.5 shrink-0 ' + iconColor}>
            {connected ? (
              <CheckCircle size={20} weight="fill" />
            ) : fresh ? (
              <PlugsConnected size={20} weight="fill" />
            ) : (
              <WarningCircle size={20} weight="fill" />
            )}
          </span>
          <div className="min-w-0 flex-1">
            <p className="text-[14px] font-medium text-ink">
              {connected ? `${name} connected` : `${verb} ${name}`}
              {account && <span className="font-normal text-ink-soft"> · {account}</span>}
            </p>
            <p className="mt-0.5 text-2xs text-ink-soft">
              {confirmDc && dcNote
                ? dcNote
                : note
                ? note
                : connected
                  ? 'Connected. Reauthorize to update scopes, refresh the token, or disconnect.'
                  : waiting
                    ? 'Waiting for your approval in the provider window…'
                    : fresh
                      ? (reason ? `${reason}. ` : '') +
                        'One tap — approve in the provider window and Neo takes it from there.'
                      : (reason
                          ? `Neo couldn't use it — ${reason}.`
                          : "Neo couldn't use it — the sign-in expired or was revoked.") +
                        ' Reconnect to restore access.'}
              {!confirmDc && link && (
                <> <a href={link} target="_blank" rel="noopener noreferrer" className="underline">Open the page</a></>
              )}
            </p>
            {blocked && !connected && (
              <p className="mt-1 text-2xs leading-snug text-ink-soft">
                {blocked}{' '}
                {alt?.label
                  ? `Neo will use ${alt.label} instead. It needs nobody's approval.`
                  : 'Your workspace admin can set it up; ask Neo and it will log the request.'}
              </p>
            )}
          </div>
        </div>
        {bsPlatform && (
          <div className={'border-t bg-canvas/30 px-4 py-2 ' + footBorder}>
            <RemoteControlBar
              runtime={runtime}
              onRuntime={next => {
                setRuntime(next)
                setPicked(true)
                // Remember it: a site that MUST run on a real device shouldn't
                // need re-picking every sign-in. Fire and forget — failing to
                // persist a preference must never block the sign-in itself.
                if (slug) setConnectionRuntime(slug, next).catch(() => {})
              }}
              devices={devices}
              loaded={devicesLoaded}
              verb={verb}
              noun="this sign-in"
            />
          </div>
        )}
        <div
          className={
            'flex flex-wrap items-center justify-end gap-2 border-t bg-canvas/40 px-3 py-2 ' +
            footBorder
          }
        >
          <a
            href="/app/integrations"
            className="mr-auto inline-flex items-center gap-1.5 rounded-pill px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink-muted transition-colors hover:bg-bubble hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-ink/30"
          >
            <PlugsConnected size={14} weight="bold" />
            All connections
          </a>

          {showRefresh && (
            <button
              type="button"
              onClick={runRefresh}
              disabled={busy !== null || waiting}
              className={pillBase + ' bg-bubble text-ink-soft hover:text-ink focus-visible:ring-ink/30'}
            >
              {busy === 'refresh' ? (
                <CircleNotch size={14} weight="bold" className="animate-spin" />
              ) : (
                <ArrowsClockwise size={14} weight="bold" />
              )}
              Refresh
            </button>
          )}

          {showDisconnect && (
            <button
              type="button"
              onClick={runDisconnect}
              onBlur={() => setConfirmDc(false)}
              disabled={busy !== null || waiting}
              className={
                pillBase +
                (confirmDc
                  ? ' bg-red text-on-red hover:brightness-110 focus-visible:ring-red'
                  : ' bg-red-soft text-red-deep hover:brightness-105 focus-visible:ring-red')
              }
            >
              {busy === 'disconnect' ? (
                <CircleNotch size={14} weight="bold" className="animate-spin" />
              ) : (
                <Plugs size={14} weight="bold" />
              )}
              {confirmDc ? 'Confirm disconnect' : 'Disconnect'}
            </button>
          )}

          {showConnect && (
            <button
              type="button"
              onClick={() => void openFlow()}
              disabled={busy !== null || waiting}
              className={
                pillBase +
                (connected
                  ? ' bg-bubble text-ink-soft hover:text-ink focus-visible:ring-ink/30'
                  : fresh
                    ? ' bg-blue text-on-blue hover:brightness-110 focus-visible:ring-blue focus-visible:ring-offset-2 focus-visible:ring-offset-paper'
                    : ' bg-amber text-on-amber hover:brightness-110 focus-visible:ring-amber focus-visible:ring-offset-2 focus-visible:ring-offset-paper')
              }
            >
              {waiting ? (
                <CircleNotch size={14} weight="bold" className="animate-spin" />
              ) : (
                <ArrowClockwise size={14} weight="bold" />
              )}
              {connectLabel}
            </button>
          )}
          {showConnect && bsPlatform && threadTask && (
            <button
              type="button"
              data-testid="connect-open-window"
              onClick={() => void openFlow(true)}
              disabled={busy !== null || waiting}
              title="The same sign-in, in its own window"
              className={pillBase + ' bg-bubble text-ink-soft hover:text-ink focus-visible:ring-ink/30'}
            >
              <ArrowSquareOut size={14} weight="bold" />
              Own window
            </button>
          )}
        </div>
      </article>
    </div>
  )
}
