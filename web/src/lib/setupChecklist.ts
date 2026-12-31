/**
 * "Finish setting up Neo" — what a fresh install still needs.
 *
 * A new install of Neo on a Mac needs several grants before it works, and each
 * one fails SILENTLY when missing: notifications never arrive, the mic button
 * does nothing, the desktop app quit an hour ago and Settings still looked
 * fine, macOS never let it read Messages. This module turns what the browser
 * and the desktop app's beat (/api/desktop/status → devices[].setup, written
 * by desktop/setup_check.js) report into one list: each item OK, MISSING (with
 * the fix) or UNKNOWN (can't tell — never nagged about).
 *
 * Pure on purpose: the card (components/SetupChecklist.tsx) gathers the
 * state, this decides, and the tests drive this directly.
 */

/** What the desktop app reports about its own Mac (0.8.2+). null fields = not
 *  applicable on this platform; a null `setup` = an app too old to say. */
export type DeviceSetup = {
  accessibility?: boolean | null
  screen?: string | null
  full_disk?: string | null
  automation_messages?: string | null
  login_item?: boolean | null
  login_item_disabled?: boolean | null
  app_name?: string | null
  old_copies?: number | null
}

/** The slice of a /api/desktop/status device this checklist reads. */
export type SetupDevice = {
  device_id?: string
  label: string
  owned?: boolean
  online?: boolean
  quiet?: boolean
  seconds_ago?: number | null
  platform?: string | null
  version?: string | null
  update_available?: boolean
  latest_version?: string | null
  setup?: DeviceSetup | null
  /** The iMessage relay's self-report (every desktop build since 0.6). Its
   *  lastError names Full Disk Access when macOS blocks chat.db — the only
   *  FDA signal an app older than 0.8.2 gives. */
  imessage?: { running?: boolean; supported?: boolean; lastError?: string | null } | null
  /** Its last heartbeat came from the network this browser is on. */
  same_network?: boolean
}

export type BrowserSetup = {
  /** Notification.permission, or 'unsupported' (no Notification/Push API). */
  notification: NotificationPermission | 'unsupported'
  /** The server has push configured (VAPID keys). Without it there is
   *  nothing a user can grant, so the item is not shown at all. */
  pushEnabled: boolean
  /** This browser already holds a push subscription. */
  pushSubscribed: boolean
  /** navigator.permissions microphone state; 'unknown' when the browser
   *  can't be asked without prompting. */
  mic: PermissionState | 'unsupported' | 'unknown'
  /** This device has granted the mic before (MIC_GRANTED_KEY). iOS reports
   *  'prompt' again on every launch of a home-screen app even after a grant,
   *  so 'prompt' + this is NOT a missing setup step. */
  micGrantedBefore?: boolean
  /** Why the last attempt to sign this browser up for push failed. */
  pushError?: string | null
}

export type SetupStatus = 'ok' | 'missing' | 'unknown'

export type SetupAction =
  | { kind: 'push'; label?: string }
  | { kind: 'mic' }
  | { kind: 'pane'; href: string }
  | { kind: 'link'; to: string; label: string }
  /** Real buttons that DO the step (Avery: "shouldn't I have a
   *  button when I click on all these things to do it?"): neo:// links into
   *  the desktop app, direct downloads, System Settings panes. */
  | { kind: 'buttons'; buttons: SetupButton[] }

export type SetupButton = { label: string; href: string; download?: boolean; primary?: boolean }

/** Where this server's desktop app can be downloaded, already resolved to
 *  this computer (Mac arch / Windows). null = the server has none. */
export type DesktopDownload = { url: string; version?: string | null } | null

/** Context the device items need to offer real buttons. */
export type DeviceItemOpts = {
  download?: DesktopDownload
  origin?: string
  /** Internal: the rows are about a Mac this window is NOT proven to be on,
   *  so the how-to says where to do it instead of "click Grant". */
  remote?: boolean
  /** The computer this window is on, for its install words. */
  isWindows?: boolean
}

export type SetupItem = {
  id: string
  title: string
  /** What it is for / what to do, in plain words. */
  detail: string
  status: SetupStatus
  action?: SetupAction
  /** Needed for Neo to work on this device at all. An UNKNOWN required
   *  item is still raised (with "can't confirm"), unlike an optional one. */
  required?: boolean
  /** The computer a device row is about, by its short name ("Owners-Mac-mini").
   *  The card says "Asking on <it>…" after a Grant. */
  device?: string
}

/** What the Neo desktop app says about the computer its window runs on
 *  (0.8.7+, window.echo.thisDevice()). A browser tab has none. */
export type SelfDevice = {
  device_id?: string | null
  label?: string | null
  hostname?: string | null
  platform?: string | null
  version?: string | null
} | null

/** The exact System Settings panes (same URLs as desktop/setup_check.js). */
const PANE_BASE = 'x-apple.systempreferences:com.apple.preference.security?'
export const MAC_PANES = {
  accessibility: PANE_BASE + 'Privacy_Accessibility',
  full_disk: PANE_BASE + 'Privacy_AllFiles',
  screen: PANE_BASE + 'Privacy_ScreenCapture',
  automation_messages: PANE_BASE + 'Privacy_Automation',
  login_item: 'x-apple.systempreferences:com.apple.LoginItems-Settings.extension',
} as const

/** What each macOS grant is FOR. */
export const MAC_PURPOSE = {
  accessibility: 'Required. Lets Neo use the keyboard and mouse when it works on this Mac for you.',
  full_disk: 'Required. Lets Neo read Messages (so your iMessages reach Neo) and protected folders on this Mac.',
  screen: 'Required. Lets Neo see the screen while it works on this Mac for you.',
  automation_messages: 'Lets Neo send the texts you approve through Messages.',
  login_item: 'Starts Neo when you log in, so it stays reachable after a restart.',
} as const

/** First desktop build that answers neo://open and neo://setup?item=. */
export const GRANT_LINK_VERSION = '0.8.4'

export function versionAtLeast(v: string | null | undefined, min: string): boolean {
  if (!v) return false
  const a = v.split('.').map(n => parseInt(n, 10) || 0)
  const b = min.split('.').map(n => parseInt(n, 10) || 0)
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    if ((a[i] || 0) !== (b[i] || 0)) return (a[i] || 0) > (b[i] || 0)
  }
  return true
}

/** "Open Neo": a neo:// link launches the app if it is installed. 0.8.4+
 *  knows neo://open; older Neo builds only know neo://connect (which asks
 *  "Connect Neo to <host>?" — harmless, same server). */
export function openNeoHref(version: string | null | undefined, origin: string): string {
  if (versionAtLeast(version, GRANT_LINK_VERSION) || !origin) return 'neo://open'
  return `neo://connect?server=${encodeURIComponent(origin)}`
}

export function grantHref(key: string): string {
  return `neo://setup?item=${encodeURIComponent(key)}`
}

function downloadButton(dl: DesktopDownload | undefined, label = 'Download Neo'): SetupButton[] {
  return dl?.url ? [{ label, href: dl.url, download: true }] : []
}

/** A device not heard from in this long is treated as retired, not "not
 *  running" — an old pairing must not nag forever. */
export const STALE_DEVICE_SECS = 7 * 86400

export function agoText(secs?: number | null): string {
  if (secs == null) return 'never'
  if (secs < 90) return 'just now'
  if (secs < 3600) return `${Math.round(secs / 60)} min ago`
  if (secs < 86400) return `${Math.round(secs / 3600)} h ago`
  return `${Math.round(secs / 86400)} d ago`
}

/** A device row's one-word state. `quiet` (heard from within the dispatch
 *  TTL, not in the last few minutes) is NOT running: the app has quit or the
 *  Mac is asleep. */
export function deviceRunning(d: Pick<SetupDevice, 'online' | 'quiet'>): boolean {
  return !!d.online && !d.quiet
}

function tri(ok: boolean | null | undefined): SetupStatus {
  return ok == null ? 'unknown' : ok ? 'ok' : 'missing'
}

function tccStatus(v: string | null | undefined): SetupStatus {
  if (v === 'granted') return 'ok'
  if (v === 'denied' || v === 'restricted' || v === 'not-determined') return 'missing'
  return 'unknown'
}

/** localStorage flag: a getUserMedia({audio}) has succeeded on this device. */
export const MIC_GRANTED_KEY = 'neo-mic-granted'

/** The mic row's status. iOS/iPadOS WebKit never persists a web app's mic
 *  grant across launches: navigator.permissions says 'prompt' every time,
 *  and no Grant tap can change that. So 'prompt' there is never raised:
 *  'ok' once it has been granted on this device, else 'unknown'. */
export function micStatus(b: Pick<BrowserSetup, 'mic' | 'micGrantedBefore'>, opts: { isIOS?: boolean } = {}): SetupStatus {
  if (b.mic === 'granted') return 'ok'
  if (b.mic === 'unknown') return 'unknown'
  if (b.mic === 'prompt' && b.micGrantedBefore) return 'ok'
  if (b.mic === 'prompt' && opts.isIOS) return 'unknown'
  return 'missing'
}

export function browserItems(b: BrowserSetup, opts: { isMac?: boolean; isIOS?: boolean } = {}): SetupItem[] {
  const out: SetupItem[] = []
  if (b.notification !== 'unsupported' && b.pushEnabled) {
    const ready = b.notification === 'granted' && b.pushSubscribed
    out.push({
      id: 'browser:notifications',
      title: 'Browser notifications',
      status: ready ? 'ok' : 'missing',
      detail: ready
        ? 'Neo can notify you when a reply or approval is waiting.'
        : b.notification === 'denied'
          ? 'Blocked for this site. In Chrome, click the icon left of the address bar → Site settings → Notifications → Allow, then reload Neo.'
          : b.notification === 'granted'
            // Chrome already allows it, so there is nothing to grant: the
            // subscription is what's missing. Say so, with the real error.
            ? `Chrome allows notifications, but this app isn't signed up for them yet.${b.pushError ? ` Last try failed: ${b.pushError}.` : ''}`
            : 'So Neo can tell you when a reply or an approval is waiting.',
      action: ready || b.notification === 'denied' ? undefined
        : b.notification === 'granted' ? { kind: 'push', label: 'Retry' } : { kind: 'push' },
    })
  }
  if (b.mic !== 'unsupported') {
    const micSt = micStatus(b, opts)
    out.push({
      id: 'browser:mic',
      title: 'Microphone',
      status: micSt,
      detail:
        b.mic === 'denied'
          ? 'Blocked for this site. In Chrome, click the icon left of the address bar → Site settings → Microphone → Allow'
            + (opts.isMac ? ', and check System Settings → Privacy & Security → Microphone.' : '.')
          : micSt === 'ok' && b.mic === 'prompt'
            ? 'Allowed. iPhone and iPad ask once more the first time you use the mic after opening Neo; that is iOS, not a missing setting.'
            : 'For dictation and talking to Neo hands-free.',
      action: micSt === 'ok' || b.mic === 'denied' ? undefined : { kind: 'mic' },
    })
  }
  return out
}

/** The grants a Mac needs before Neo can use it as a remote device:
 *  raised even when the app can't confirm them. */
export const REQUIRED_MAC = ['full_disk', 'accessibility', 'screen'] as const

/** Which device is this browser on? Only that device's items are shown:
 *  a phone can do nothing about a Mac's Full Disk Access.
 *    none    — a phone/tablet, or still loading: no device items at all
 *    device  — this one
 *    several — more than one could be (two Macs on one network). Neo does NOT
 *              ask "which computer is this?" (Avery: "they should
 *              only have the one option"): each one's items are listed under
 *              its own name instead, so nothing reads as being about the
 *              wrong machine.
 *    absent  — a computer with no Neo desktop app found */
export type ThisDevice =
  | { kind: 'none' }
  /** `guess`: picked by network, not proven. A neo:// link opens Neo on the
   *  computer it is clicked on, so a guessed device gets no Grant. */
  | { kind: 'device'; device: SetupDevice; guess?: boolean }
  | { kind: 'several'; devices: SetupDevice[] }
  | { kind: 'absent' }

/** The paired device the desktop app says this window runs on: its server
 *  device_id, else its exact label, else a unique host-name match. */
export function matchSelf(devices: SetupDevice[], self: SelfDevice | undefined): SetupDevice | null {
  if (!self) return null
  if (self.device_id) {
    const d = devices.find(x => x.device_id === self.device_id)
    if (d) return d
  }
  if (self.label) {
    const d = devices.filter(x => x.label === self.label)
    if (d.length === 1) return d[0]
  }
  const host = shortDeviceName(self.hostname || self.label || '')
  if (!host) return null
  const d = devices.filter(x => shortDeviceName(x.label) === host)
  return d.length === 1 ? d[0] : null
}

export function pickThisDevice(
  devices: SetupDevice[] | null,
  opts: { isDesktop?: boolean; isMac?: boolean; isWindows?: boolean; self?: SelfDevice } = {},
): ThisDevice {
  if (!opts.isDesktop || devices == null) return { kind: 'none' }
  const mine = devices.filter(d => d.owned !== false && (d.seconds_ago ?? Infinity) <= STALE_DEVICE_SECS)
  // The desktop app's own word beats every guess below.
  const me = matchSelf(mine, opts.self)
  if (me) return { kind: 'device', device: me }
  const plat = opts.isMac ? 'darwin' : opts.isWindows ? 'win32' : null
  const fits = mine.filter(d => !plat || !d.platform || d.platform === plat)
  if (fits.length === 0) return { kind: 'absent' }
  if (fits.length === 1) return { kind: 'device', device: fits[0] }
  const here = fits.filter(d => d.same_network)
  if (here.length === 1) return { kind: 'device', device: here[0], guess: true }
  return { kind: 'several', devices: here.length > 1 ? here : fits }
}

/** "Owners-MacBook-Air.local · owneruser" -> "Owners-MacBook-Air". */
export function shortDeviceName(label: string): string {
  return (label || '').split(' · ')[0].replace(/\.local$/i, '').trim() || label || 'this computer'
}

/** The name macOS lists the app under in System Settings. A Mac still
 *  running the app bundled as Echo shows "Echo" there, so telling the
 *  person to switch "Neo" on sends them looking for a row that isn't
 *  there. */
export function macAppName(d: Pick<SetupDevice, 'setup'>): 'Neo' | 'Echo' {
  return d.setup?.app_name === 'Echo' ? 'Echo' : 'Neo'
}

const PANE_NAMES: Record<keyof typeof MAC_PANES, string> = {
  accessibility: 'Privacy & Security → Accessibility',
  full_disk: 'Privacy & Security → Full Disk Access',
  screen: 'Privacy & Security → Screen Recording',
  automation_messages: 'Privacy & Security → Automation',
  login_item: 'General → Login Items',
}

/** Rows about a computer this window can't prove it is on: named for it, and
 *  no button that acts on THIS computer (a neo:// link, a System Settings
 *  pane, a download all land here, not there). Earlier, two Macs both
 *  got Grant buttons; the other Mac's Grant opened Neo on this one. */
function elsewhere(d: SetupDevice, opts: DeviceItemOpts): SetupItem[] {
  const name = shortDeviceName(d.label)
  const named = (t: string) => t.replace(/\bthis (Mac|computer)\b/g, name)
  return thisDeviceItems({ kind: 'device', device: d }, { ...opts, remote: true }).map(i => {
    const title = named(i.title)
    return {
      ...i,
      title: title === i.title ? `${i.title} on ${name}` : title,
      detail: named(i.detail),
      // Only server-side actions (Update is a command to that device) stay.
      action: i.action?.kind === 'link' ? i.action : undefined,
    }
  })
}

function fdaFromRelay(d: SetupDevice): SetupStatus {
  const err = d.imessage?.lastError || ''
  if (/full disk access|not readable/i.test(err)) return 'missing'
  if (d.imessage?.running && !err) return 'ok'
  return 'unknown'
}

/** Items for ONE device: the one this browser is on. */
export function thisDeviceItems(t: ThisDevice, opts: DeviceItemOpts = {}): SetupItem[] {
  if (t.kind === 'none') return []
  const origin = opts.origin || ''
  if (t.kind === 'absent') {
    return [{
      id: 'desktop:none',
      title: 'Neo desktop app',
      status: 'missing',
      detail: opts.download?.url
        ? opts.isWindows
          ? 'Not on this computer yet. It lets Neo use your browser and this computer for you. Download it, open the file, and follow the installer.'
          : 'Not on this computer yet. It lets Neo use your browser, Messages and this computer for you. Download it, open the file, and move Neo into Applications.'
        : `Not running on this computer. It lets Neo use your browser${opts.isWindows ? '' : ', Messages'} and this computer for you.`,
      action: opts.download?.url
        ? { kind: 'buttons', buttons: [
            { ...downloadButton(opts.download)[0], primary: true },
            { label: 'Already installed? Open Neo', href: openNeoHref(null, origin) },
          ] }
        : { kind: 'link', to: '/settings/desktop', label: 'Get the app' },
    }]
  }
  if (t.kind === 'several') {
    // Neo can't tell which of these this window is on (no desktop app here
    // to ask, or one older than 0.8.7): each one's rows, under its own name,
    // and none with a button that would act on the wrong Mac.
    return t.devices.flatMap(d => elsewhere(d, opts))
  }
  if (t.guess) return elsewhere(t.device, opts)
  const d = t.device
  const name = shortDeviceName(d.label)
  const key = d.device_id || d.label
  const isMac = d.platform === 'darwin'
  const kind = isMac ? 'Mac' : 'computer'
  const out: SetupItem[] = []
  const running = deviceRunning(d)
  // A build older than the Neo rename (Echo 0.6/0.7) can't take a neo:// link
  // and its updater can stall: the download IS the fix there.
  const oldEcho = !versionAtLeast(d.version, '0.8.0')
  if (!running) {
    out.push({
      id: `${key}:running`,
      title: `Neo isn't running on this ${kind}`,
      status: 'missing',
      required: true,
      device: name,
      detail: `${d.label} last checked in ${agoText(d.seconds_ago)}. `
        + (opts.remote ? `Open Neo on ${name}${isMac ? ' (it may still be called Echo there)' : ''}.` : oldEcho
          ? `This ${kind} has an old build (${d.version || 'unknown'}${isMac ? ', called Echo' : ''}). Download the new one and open it; it replaces the old app.`
          : `Click Open Neo${isMac ? ' (or open it from Applications; it may still be called Echo)' : ''}. Not installed any more? Download it.`),
      action: { kind: 'buttons', buttons: oldEcho
        ? [{ ...(downloadButton(opts.download)[0] || { label: 'Get the app', href: '/settings/desktop' }), primary: true }]
        : [{ label: 'Open Neo', href: openNeoHref(d.version, origin), primary: true }, ...downloadButton(opts.download, 'Download')] },
    })
  }
  if (d.update_available) {
    const latest = d.latest_version ? `Version ${d.latest_version} is available${d.version ? ` (it has ${d.version})` : ''}.` : 'A newer version is available.'
    // Not running (or too old to update itself): only a download fixes it.
    const manual = !running || oldEcho
    if (!(manual && !running && oldEcho && opts.download?.url)) { // that case is covered by the row above
      out.push({
        id: `${key}:update`,
        title: 'Update Neo on this ' + kind,
        status: 'missing',
        detail: manual
          ? isMac
            ? `${latest} Download it, open the file and move Neo into Applications, replacing the old one.`
            : `${latest} Download it and open the file. It replaces the old one.`
          : `${latest} Neo updates itself when you click Update.`,
        action: manual && opts.download?.url
          ? { kind: 'buttons', buttons: [{ ...downloadButton(opts.download, `Download ${d.latest_version || 'update'}`)[0], primary: true }] }
          : { kind: 'link', to: '/settings/devices', label: 'Update' },
      })
    }
  }
  const s = d.setup
  if (s?.old_copies) {
    out.push({
      id: `${key}:old_copies`,
      title: 'Old Echo copy on this ' + kind,
      status: 'missing',
      detail: 'An older Neo or Echo app is still installed and can open the wrong server. In the Neo menu-bar icon: Setup checklist → remove.',
    })
  }
  if (!isMac) return out
  // An app too old to self-check (pre-0.8.2) still gets the required grants
  // listed: Full Disk Access from the relay's own error, the rest as
  // "can't confirm" with the button that opens the right pane.
  const reported = !!s
  const mac: [keyof typeof MAC_PANES, string, SetupStatus][] = [
    ['full_disk', 'Full Disk Access',
      s?.full_disk != null ? (tccStatus(s.full_disk) === 'unknown' ? fdaFromRelay(d) : tccStatus(s.full_disk)) : fdaFromRelay(d)],
    ['accessibility', 'Accessibility', reported ? tri(s!.accessibility) : 'unknown'],
    ['screen', 'Screen Recording', reported ? tccStatus(s!.screen) : 'unknown'],
  ]
  if (reported && s!.automation_messages != null) {
    mac.push(['automation_messages', 'Automation → Messages', tccStatus(s!.automation_messages)])
  }
  if (reported && !s!.login_item_disabled && s!.login_item != null) {
    mac.push(['login_item', 'Open at login', tri(s!.login_item)])
  }
  // Grant (0.8.4+, running): Neo itself asks macOS, which is what puts Neo
  // in the Accessibility / Screen Recording list at all, then opens the pane.
  // Otherwise the pane opens, and the detail says how to add Neo with "+"
  // (macOS only lists an app there after it has asked).
  const canGrant = running && versionAtLeast(d.version, GRANT_LINK_VERSION)
  // What System Settings calls the app on THIS Mac.
  const app = macAppName(d)
  for (const [k, title, status] of mac) {
    const required = (REQUIRED_MAC as readonly string[]).includes(k)
    const how = opts.remote
      ? ` Do this on ${name}: open Neo there and click Grant, or in System Settings → ${PANE_NAMES[k]}, switch ${app} on.`
      : canGrant
      ? (k === 'full_disk'
        ? ` Click Grant: System Settings opens with ${app} shown in Finder beside it. Drag ${app} into the list and switch it on.`
        : k === 'login_item' ? '' : ` Click Grant, then allow ${app} in the box macOS shows.`)
      : (k === 'login_item' ? '' : ` In System Settings, switch ${app}${oldEcho && app === 'Neo' ? ' (or Echo)' : ''} on. Not in the list? Click + under the list and pick it from Applications.`)
    const unsure = status === 'unknown' && required
      ? ` ${reported ? "Neo can't confirm it yet." : `Neo ${d.version || 'on this Mac'} can't check this.`}`
      : ''
    out.push({
      id: `${key}:${k}`,
      title,
      status,
      required,
      device: name,
      detail: `${MAC_PURPOSE[k]}${unsure}${status === 'ok' ? '' : how}`,
      action: status === 'ok'
        ? undefined
        : canGrant
          ? { kind: 'buttons', buttons: [{ label: k === 'login_item' ? 'Turn on' : 'Grant', href: grantHref(k), primary: true }] }
          : { kind: 'pane', href: MAC_PANES[k] },
    })
  }
  return out
}

export function buildChecklist(
  browser: BrowserSetup | null,
  devices: SetupDevice[] | null,
  opts: { isMac?: boolean; isIOS?: boolean; isWindows?: boolean; isDesktop?: boolean; self?: SelfDevice } & DeviceItemOpts = {},
): SetupItem[] {
  return [
    ...(browser ? browserItems(browser, opts) : []),
    ...thisDeviceItems(pickThisDevice(devices, opts), opts),
  ]
}

/** What the launch card raises: missing items, plus required ones that
 *  can't be confirmed (an unconfirmed Full Disk Access is the usual reason
 *  iMessages never reach Neo). */
export function missingItems(items: SetupItem[]): SetupItem[] {
  return items.filter(i => i.status === 'missing' || (i.required && i.status === 'unknown'))
}

/** What the launch card shows. On a Mac or Windows computer it leaves out
 *  browser notifications: the card is about the desktop app's grants, and a
 *  Grant button there did nothing visible. The row stays
 *  in Settings → Notifications, with the real error when it fails. */
export function launchCardItems(items: SetupItem[], opts: { isDesktop?: boolean } = {}): SetupItem[] {
  const missing = missingItems(items)
  return opts.isDesktop ? missing.filter(i => i.id !== 'browser:notifications') : missing
}

/** Where the launch card may appear: the installed PWA (standalone) or the
 *  Neo desktop app's own window — not an ordinary browser tab, where the
 *  checklist lives in Settings → Notifications instead. */
export function launchCardContext(env: { standalone: boolean; ua: string; embedded: boolean }): boolean {
  if (env.embedded) return false
  return env.standalone || /Electron/i.test(env.ua)
}

/** "Dismissed for this launch": sessionStorage lives exactly as long as the
 *  window, so the card returns on the next launch while anything is missing. */
export const DISMISS_KEY = 'neo-setup-card-dismissed'

/** "Don't show this again" — localStorage, so it is per device/browser and
 *  survives relaunches. The checklist stays in Settings → Notifications. */
export const HIDE_KEY = 'neo-setup-card-hidden'

/** After a Grant hands off to the desktop app: re-poll this often, and say
 *  plainly if nothing changed by NOTHING_MS. The app's beat is ~30s, so
 *  polling continues quietly to POLL_UNTIL_MS. */
export const GRANT_POLL_MS = 5000
export const GRANT_NOTHING_MS = 20000
export const GRANT_POLL_UNTIL_MS = 60000

/** Shown under a row while a Grant is in flight. The row turning OK (or
 *  leaving the card) is the success signal; this only ever says "waiting"
 *  or "nothing changed". */
export function grantNote(phase: 'idle' | 'asking' | 'nothing', item: Pick<SetupItem, 'device'>): string | null {
  const where = item.device || 'this Mac'
  if (phase === 'asking') return `Asking on ${where}…`
  if (phase === 'nothing') {
    return `Nothing has changed on ${where} yet. If macOS showed a box, allow it there and come back; `
      + `if nothing opened on ${where}, Neo may not be running on it.`
  }
  return null
}
