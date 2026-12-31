import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { detectPlatform, hasNativeApp, isStandaloneApp } from '../lib/platform'
import { Link } from 'react-router-dom'
import { CheckCircle, Circle, Question, Wrench, X } from '@phosphor-icons/react'
import { AccentButton } from './ui/AccentButton'
import { GhostButton } from './ui/GhostButton'
import { enablePush, getLastPushError, getPushState } from '../lib/push'
import { sendTestPush } from '../lib/api'
import { detectMacArch, fetchAvailability, desktopFileUrl } from './DesktopApp'
import {
  buildChecklist,
  DISMISS_KEY,
  HIDE_KEY,
  launchCardContext,
  missingItems,
  MIC_GRANTED_KEY,
  launchCardItems,
  type BrowserSetup,
  type DesktopDownload,
  type SelfDevice,
  grantNote,
  GRANT_NOTHING_MS,
  GRANT_POLL_MS,
  GRANT_POLL_UNTIL_MS,
  type SetupDevice,
  type SetupItem,
} from '../lib/setupChecklist'

/**
 * "Finish setting up Neo". Two faces over one checklist:
 *   * variant="card"  — the launch card: installed PWA / desktop app window
 *     only, shown only while something is missing, dismissible per launch or
 *     for good on this device ("Don't show this again", localStorage).
 *   Device items are for the device THIS browser is on only (pickThisDevice).
 *   * variant="pane"  — Settings → Notifications: always rendered, every item
 *     with its state, so a browser tab can find it too.
 * The decisions live in lib/setupChecklist.ts; this gathers state and acts.
 */

// One platform answer for every prompt: an iPad in desktop mode says
// "Macintosh" and must never be treated as a Mac.
function isMacUA(): boolean {
  return detectPlatform() === 'mac'
}

function isDesktopUA(): boolean {
  // A computer the desktop app exists for (Mac or Windows), not a phone,
  // tablet, Linux or ChromeOS machine.
  return hasNativeApp(detectPlatform())
}

function isWindowsUA(): boolean {
  return detectPlatform() === 'windows'
}

function isStandalone(): boolean {
  return isStandaloneApp()
}

function rememberMicGranted() {
  try { localStorage.setItem(MIC_GRANTED_KEY, '1') } catch { /* private mode */ }
}

async function micState(): Promise<BrowserSetup['mic']> {
  if (typeof navigator === 'undefined' || !navigator.mediaDevices?.getUserMedia) return 'unsupported'
  try {
    const st = await navigator.permissions?.query({ name: 'microphone' as PermissionName })
    if (st?.state === 'granted') rememberMicGranted()
    return st?.state ?? 'unknown'
  } catch {
    return 'unknown' // Firefox/Safari can't query mic without prompting
  }
}

async function loadBrowser(): Promise<BrowserSetup> {
  const [push, mic] = await Promise.all([
    getPushState().catch(() => null),
    micState(),
  ])
  return {
    notification: push?.permission ?? 'unsupported',
    pushEnabled: !!push?.enabled,
    pushSubscribed: !!push?.subscribed,
    mic,
    micGrantedBefore: readLocal(MIC_GRANTED_KEY) === '1',
    pushError: getLastPushError(),
  }
}

async function loadDevices(): Promise<SetupDevice[] | null> {
  try {
    const r = await fetch('/api/desktop/status')
    const d = (await r.json()) as { ok?: boolean; devices?: SetupDevice[] }
    return d?.ok && Array.isArray(d.devices) ? d.devices : null
  } catch {
    return null
  }
}

/** This computer's download from THIS server's /static/desktop/ (null when
 *  the server publishes none, or this isn't a Mac/Windows computer). */
async function loadDownload(): Promise<DesktopDownload> {
  const plat = detectPlatform()
  if (plat !== 'mac' && plat !== 'windows') return null
  const av = await fetchAvailability()
  let name: string | null | undefined
  if (plat === 'windows') name = av.win_installer
  else {
    const arch = await detectMacArch()
    name = arch === 'x64' ? (av.mac_zip_x64 || av.mac_zip_arm64) : (av.mac_zip_arm64 || av.mac_zip_x64)
  }
  return name ? { url: desktopFileUrl(name), version: av.version ?? null } : null
}

/** Which paired device this window runs on, from the Neo desktop app
 *  (0.8.7+ exposes window.echo.thisDevice()). null in a browser tab, a PWA,
 *  or an older app: the checklist then never offers a neo:// Grant for a
 *  Mac it can't prove it is on. */
async function loadSelf(): Promise<SelfDevice> {
  try {
    const bridge = (window as unknown as { echo?: { thisDevice?: () => Promise<SelfDevice> } }).echo
    if (typeof bridge?.thisDevice !== 'function') return null
    return (await bridge.thisDevice()) ?? null
  } catch {
    return null
  }
}

function readLocal(key: string): string | null {
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}

function writeLocal(key: string, v: string | null) {
  try {
    if (v == null) localStorage.removeItem(key)
    else localStorage.setItem(key, v)
  } catch { /* private mode */ }
}

export function useSetupChecklist(pollMs = 60000) {
  const [browser, setBrowser] = useState<BrowserSetup | null>(null)
  const [devices, setDevices] = useState<SetupDevice[] | null>(null)
  const [download, setDownload] = useState<DesktopDownload>(null)
  const [self, setSelf] = useState<SelfDevice>(null)
  useEffect(() => { void loadDownload().then(setDownload).catch(() => {}) }, [])
  // The old "Which computer is this?" answer is no longer read; drop it.
  useEffect(() => { writeLocal('neo-this-device', null) }, [])
  const refresh = useCallback(async () => {
    // Self is re-read with the devices: its device_id arrives with the
    // app's first heartbeat reply.
    const [b, d, me] = await Promise.all([loadBrowser(), loadDevices(), loadSelf()])
    setBrowser(b)
    setDevices(d)
    setSelf(me)
  }, [])
  useEffect(() => {
    let stopped = false
    const run = () => { if (!stopped) void refresh() }
    run()
    const iv = window.setInterval(run, pollMs)
    // Coming back from System Settings is the moment a grant changes.
    const onFocus = () => run()
    window.addEventListener('focus', onFocus)
    return () => {
      stopped = true
      window.clearInterval(iv)
      window.removeEventListener('focus', onFocus)
    }
  }, [refresh, pollMs])
  const items = buildChecklist(browser, devices, { isMac: isMacUA(), isIOS: detectPlatform() === 'ios', isWindows: isWindowsUA(), isDesktop: isDesktopUA(),
    self, download, origin: typeof window !== 'undefined' ? window.location.origin : '' })
  return { items, browser, refresh }
}

function StatusIcon({ status }: { status: SetupItem['status'] }) {
  if (status === 'ok') return <CheckCircle size={16} weight="fill" className="shrink-0 text-sage-deep" aria-label="Done" />
  if (status === 'missing') return <Circle size={16} weight="bold" className="shrink-0 text-amber" aria-label="Missing" />
  return <Question size={16} weight="bold" className="shrink-0 text-ink-muted" aria-label="Unknown" />
}

function isGrantHref(href: string): boolean {
  return href.startsWith('neo://setup')
}

function useGrantWatch(onDone: () => void) {
  const [phase, setPhase] = useState<'idle' | 'asking' | 'nothing'>('idle')
  const timers = useRef<number[]>([])
  const clear = () => { timers.current.forEach(t => window.clearTimeout(t)); timers.current = [] }
  useEffect(() => clear, [])
  const start = () => {
    clear()
    setPhase('asking')
    for (let t = GRANT_POLL_MS; t <= GRANT_POLL_UNTIL_MS; t += GRANT_POLL_MS) {
      timers.current.push(window.setTimeout(onDone, t))
    }
    timers.current.push(window.setTimeout(() => setPhase('nothing'), GRANT_NOTHING_MS))
  }
  return { phase, start }
}

function ItemAction({ item, onDone }: { item: SetupItem; onDone: () => void }) {
  const [busy, setBusy] = useState(false)
  const grant = useGrantWatch(onDone)
  const a = item.action
  if (!a) return null
  if (a.kind === 'pane') {
    return <GhostButton size="xs" href={a.href}>Open Settings</GhostButton>
  }
  if (a.kind === 'buttons') {
    // Plain anchors: a neo:// link hands off to the desktop app, a download
    // link saves the file, a System Settings link opens the pane. The focus
    // listener refreshes the card when the person comes back.
    // A Grant (neo://setup) is a hand-off with no reply: say we're asking,
    // re-poll the device's beat, and say so plainly if nothing changed.
    const note = grantNote(grant.phase, item)
    return (
      <div className="flex shrink-0 flex-col items-end gap-1">
        <div className="flex flex-wrap gap-1">
          {a.buttons.map(b => {
            const onClick = isGrantHref(b.href) ? () => grant.start() : undefined
            return b.primary
              ? <AccentButton key={b.href} size="xs" href={b.href} onClick={onClick}>{b.label}</AccentButton>
              : <GhostButton key={b.href} size="xs" href={b.href} onClick={onClick}>{b.label}</GhostButton>
          })}
        </div>
        {note && (
          <p className="max-w-[16rem] text-right text-[11px] leading-snug text-ink-muted" role="status"
            data-testid={`setup-grant-note-${item.id}`}>
            {note}
          </p>
        )}
      </div>
    )
  }
  if (a.kind === 'link') {
    return (
      <Link to={a.to} className="shrink-0 text-2xs font-medium text-blue underline">
        {a.label}
      </Link>
    )
  }
  const ask = async () => {
    setBusy(true)
    try {
      if (a.kind === 'push') {
        await enablePush()
      } else {
        // Must be inside the click: browsers only prompt from a user gesture.
        const s = await navigator.mediaDevices.getUserMedia({ audio: true })
        s.getTracks().forEach(t => t.stop())
        rememberMicGranted()
      }
    } catch {
      /* denied or dismissed — the refresh shows the new state */
    } finally {
      setBusy(false)
      onDone()
    }
  }
  return (
    <AccentButton size="xs" uppercase disabled={busy} onClick={() => void ask()}>
      {busy ? 'Asking…' : (a.kind === 'push' && a.label) || 'Grant'}
    </AccentButton>
  )
}

function TestNotification({ show }: { show: boolean }) {
  const [state, setState] = useState<'idle' | 'sending' | 'sent' | 'failed' | 'too_soon'>('idle')
  if (!show) return null
  const send = async () => {
    setState('sending')
    try {
      const r = await sendTestPush()
      setState(r.ok ? 'sent' : r.error === 'too_soon' ? 'too_soon' : 'failed')
    } catch {
      setState('failed')
    }
  }
  return (
    <div className="mt-2 flex items-start gap-2 text-[11px] leading-snug text-ink-muted">
      <p className="min-w-0 flex-1">
        On a Mac, Chrome can say notifications are allowed while System Settings → Notifications
        still blocks Google Chrome. Send one to be sure.
        {state === 'sent' && ' Sent — if nothing appeared, allow Chrome in System Settings → Notifications.'}
        {state === 'failed' && ' Could not send one.'}
        {state === 'too_soon' && ' Wait a few seconds and try again.'}
      </p>
      <GhostButton size="xs" disabled={state === 'sending'} onClick={() => void send()}>
        Send test notification
      </GhostButton>
    </div>
  )
}

/** A row whose action is a set of options (a device picker, Download + Open
 *  Neo) puts them UNDER its text. Beside it, the buttons ate the row and the
 *  title wrapped one word per line (Avery's screenshot). */
function stacked(i: SetupItem): boolean {
  const a = i.action
  return !!a && a.kind === 'buttons' && a.buttons.length > 1
}

function ItemList({ items, onDone }: { items: SetupItem[]; onDone: () => void }) {
  return (
    <ul className="flex flex-col gap-2">
      {items.map(i => (
        <li key={i.id} className="flex items-start gap-2" data-testid={`setup-item-${i.id}`} data-status={i.status}>
          <StatusIcon status={i.status} />
          <div className="min-w-0 flex-1">
            <p className="text-[13px] font-medium leading-snug text-ink">{i.title}</p>
            <p className="text-[11px] leading-snug text-ink-muted">{i.detail}</p>
            {i.status !== 'ok' && stacked(i) && (
              <div className="mt-1.5" data-testid={`setup-actions-${i.id}`}>
                <ItemAction item={i} onDone={onDone} />
              </div>
            )}
          </div>
          {i.status !== 'ok' && !stacked(i) && <ItemAction item={i} onDone={onDone} />}
        </li>
      ))}
    </ul>
  )
}

/** Settings → Notifications: the whole list, every state. */
export function SetupChecklistPane() {
  const { items, browser, refresh } = useSetupChecklist(30000)
  const [hidden, setHidden] = useState(() => readLocal(HIDE_KEY) === '1')
  if (!browser) {
    return <p className="text-[12px] text-ink-muted">Checking…</p>
  }
  const missing = missingItems(items).length
  return (
    <div>
      <p className="mb-2 text-[12px] text-ink-muted">
        {missing === 0 ? 'Everything Neo needs is set up.' : `${missing} thing${missing === 1 ? '' : 's'} left to set up.`}
      </p>
      <ItemList items={items} onDone={() => void refresh()} />
      <TestNotification show={isMacUA() && !!browser?.pushEnabled && browser.notification === 'granted'} />
      {hidden && (
        <div className="mt-2 flex flex-wrap gap-3 text-[11px] text-ink-muted">
          {hidden && (
            <button type="button" className="underline" onClick={() => { writeLocal(HIDE_KEY, null); setHidden(false) }}>
              Show the setup card at launch again
            </button>
          )}
        </div>
      )}
    </div>
  )
}

function dismissedThisLaunch(): boolean {
  try {
    return sessionStorage.getItem(DISMISS_KEY) === '1'
  } catch {
    return false
  }
}

/** The launch card: installed PWA / desktop app window, only while missing. */
export function SetupChecklistCard({ embedded = false }: { embedded?: boolean }) {
  const eligible = launchCardContext({
    standalone: isStandalone(),
    ua: typeof navigator !== 'undefined' ? navigator.userAgent : '',
    embedded,
  })
  const [dismissed, setDismissed] = useState(() => dismissedThisLaunch() || readLocal(HIDE_KEY) === '1')
  if (!eligible || dismissed) return null
  return <LaunchCard
    onDismiss={() => {
      try { sessionStorage.setItem(DISMISS_KEY, '1') } catch { /* private mode */ }
      setDismissed(true)
    }}
    onNeverAgain={() => {
      writeLocal(HIDE_KEY, '1')
      setDismissed(true)
    }}
  />
}

function LaunchCard({ onDismiss, onNeverAgain }: { onDismiss: () => void; onNeverAgain: () => void }) {
  const { items, refresh } = useSetupChecklist()
  const missing = launchCardItems(items, { isDesktop: isDesktopUA() })
  if (missing.length === 0) return null
  // Portaled to <body> above the pin dock (z-40): inside the app tree a
  // transformed ancestor re-anchored "fixed" and the iPad's pinned pane
  // cut the card off on the right (Avery's screenshot).
  return createPortal(
    <div className="fixed inset-x-0 bottom-0 z-[60] px-4 pb-[max(env(safe-area-inset-bottom),0.75rem)]" role="region" aria-label="Finish setting up Neo">
      <div className="mx-auto max-h-[70vh] max-w-[34rem] overflow-y-auto rounded-card border border-line bg-paper px-4 py-3 shadow-lift">
        <div className="mb-2 flex items-center gap-2">
          <Wrench size={16} weight="bold" className="text-blue" />
          <p className="flex-1 text-[14px] font-semibold text-ink">Finish setting up Neo</p>
          <button type="button" aria-label="Dismiss" onClick={onDismiss}
            className="rounded-pill p-1 text-ink-muted hover:text-ink">
            <X size={14} weight="bold" />
          </button>
        </div>
        <ItemList items={missing} onDone={() => void refresh()} />
        <div className="mt-2 flex justify-end">
          <button type="button" onClick={onNeverAgain} className="text-[11px] text-ink-muted underline hover:text-ink">
            Don't show this again on this device
          </button>
        </div>
      </div>
    </div>,
    document.body,
  )
}
