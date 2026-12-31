import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import {
  ArrowLeft,
  ArrowRight,
  ArrowClockwise,
  ArrowsIn,
  ArrowsOut,
  ArrowSquareIn,
  ArrowSquareOut,
  ClipboardText,
  Compass,
  Copy,
  CreditCard,
  Globe,
  Key,
  Keyboard,
  MagnifyingGlassMinus,
  MagnifyingGlassPlus,
  X,
} from '@phosphor-icons/react'
import { addVaultSite, ApiError, fetchVaultOtp, revealVaultEntry, runPanePilot, type VaultEntry } from '../../lib/api'
import { onTypeCodeRequest } from '../../lib/vaultCodeBus'
import { releaseFocusWithin } from '../../lib/releaseFocus'
import { openExternal } from '../../lib/openExternal'
import { cleanPaste, PASTE_HINT, readClipboard } from '../../lib/panePaste'
import { COPY_OFFER_MS, describeCopy, writeClipboard } from '../../lib/paneCopy'
import {
  cachedFrame,
  dismissGone,
  forgetFrame,
  parseGone,
  lastControl,
  rememberControl,
  rememberFrame,
  showStrip,
  tabLabel,
  tabsForDevice,
  type PaneGone,
  type PaneTab,
} from '../../lib/paneTabs'
import {
  PaneVault,
  bestSignIn,
  lastUsed,
  otpSource,
  rememberLastUsed,
  signInBarVisible,
  siteFamily,
  siteToOffer,
  useVaultEntries,
  type LoginState,
} from './PaneVault'
import { RemoteControlBar, resolveRuntime, useRuntimeDevices, type Driver } from './RemoteControlBar'
import { AddAuthenticator, PaneSavePrompt, type CredOffer, type CredSaved } from './PaneSavePrompt'
import { VaultEntryDetail, type Proposed } from '../vault/VaultEntryDetail'
import { HomeVmView, type VmCtl } from './HomeVmView'
import { useHomeVms, vmTabLabel } from '../../lib/homeVm'
import { AllBrowsersMenu } from './AllBrowsersMenu'
import {
  attachSurface,
  elsewhereCount,
  surfaceDev,
  surfaceRuntime,
  useBrowserSurfaces,
  watchOnly,
  type Surface,
} from '../../lib/browserSurfaces'
import { predictedVisibleBottom, readPaneKeyboard, usePaneKeyboard, visibleFraction } from '../../lib/paneKeyboard'
import { NO_ZOOM, ZOOM_MAX, ZOOM_MIN, ZOOM_STEP, pinch, zoomAt, zoomTransform, type Zoom } from '../../lib/paneZoom'
import { fetchPaneStall, STALL_POLL_MS, stallHost, type PaneStall } from '../../lib/paneStall'

const DOUBLE_TAP_MS = 400
const DOUBLE_TAP_PX = 30

/** A remote-desktop web client: the page is one canvas, so a tap is a click on
 *  the Windows desktop and never a reason to raise the phone keyboard. */
const NARROW_QUERY = '(max-width: 639.98px)'

export function isRemoteDesktopHost(host: string): boolean {
  const h = (host || '').toLowerCase()
  return (
    h === 'windows.cloud.microsoft' ||
    h.endsWith('.windows.cloud.microsoft') ||
    h === 'client.wvd.microsoft.com' ||
    h.endsWith('.wvd.microsoft.com')
  )
}

/**
 * The live browser in the right pane. A link
 * clicked in a thread opens here as Neo's streamed browser: the same
 * /ws/browser-session engine the sign-in window uses, in "web" mode (start
 * on the clicked URL, never capture anything). Frames arrive as JPEGs; taps,
 * scrolls and typing go back as normalized input.
 *
 * Co-work: the same remote-control strip as the sign-in card —
 * pick the computer it runs on, see where it actually runs, and hand the
 * wheel over ("Neo is driving / You're driving"). A turn drives this tab on
 * ANY runtime through POST /api/browser-pane/<task>/act; while the human
 * holds the wheel that returns human_driving and lights "Let Neo drive" here.
 *
 * One-tap sign-in: when the page shows a login field and the vault has a
 * match for this site family, a slim "Sign in as <user>" bar runs the whole
 * flow (username, password, method chooser, authenticator code).
 *
 * Drawn natively rather than framing /browser-session/<p>: nginx sends
 * X-Frame-Options DENY for Neo's own pages, so an iframe would be blank.
 */

type Where = { where: 'device' | 'server' | ''; device: string; dev?: string }

type Status =
  | { kind: 'connecting' }
  | { kind: 'live' }
  | { kind: 'error'; msg: string; retry: boolean }
  | { kind: 'closed' }

const MOVE_THROTTLE_MS = 40

type SignIn = { stage: string; ok: boolean; msg: string } | null

/** One plain line per sign-in stage (the server's own text wins). */
const STAGE_TEXT: Record<string, string> = {
  username: 'Entering your username…',
  password: 'Entering your password…',
  chooser: 'Choosing "use a verification code"…',
  otp_wanted: 'Getting your authenticator code…',
  done: 'Signed in.',
  no_field: "Couldn't find a sign-in field on this page.",
  timeout: 'The page stopped responding. Finish on the page.',
  password_rejected: 'The site rejected the password.',
  otp_rejected: 'The site rejected the code. Tap Code to try a fresh one.',
  otp_missing: 'This page wants a code and no authenticator in your vault matches. Enter it on the page.',
  error: 'Sign-in stopped. Finish on the page.',
  needs_human: 'Neo stopped and needs you. Check the page.',
  // Pane Pilot states: a wall is the human's turn, a model
  // outage is not — and Neo resumes by itself once the page moves on.
  waiting_on_you: 'Your turn: finish the sign-in here. Neo continues by itself.',
  resumed: 'Past the sign-in. Neo is continuing.',
  retrying: "The pilot's model didn't answer. Neo is retrying — nothing to do.",
  model_unavailable: "The pilot's model didn't answer. Neo will retry — nothing to do.",
  expired: 'Neo stopped watching this sign-in.',
}

/** The page's card fields, as the server's `payment` beat reports them. */
export type PaymentState = { has: boolean; fields: string[]; unreachable: string[] }

/** "Fill card" lists cards only — never a login or a note. */
export function cardEntries(entries: VaultEntry[] | null): VaultEntry[] {
  return (entries || []).filter(e => e.kind === 'card')
}

/** One plain line for a card fill (booleans only ever come back). */
/** Plain-English reason a pane upload did not land (server error codes). */
export function fileErrorText(code: string): string {
  switch (code) {
    case 'too_large':
      return 'That is more than 10 MB. Pick a smaller file.'
    case 'too_many_files':
      return 'Too many files at once. Pick up to 10.'
    case 'no_chooser':
      return 'The page is not asking for a file any more. Click its upload button again.'
    case 'page_refused':
      return 'The page did not take the file. Click its upload button again.'
    default:
      return 'Could not read that file. Try another one.'
  }
}

/** A File as plain base64 (no data: prefix). */
export async function fileToBase64(f: Blob): Promise<string> {
  const bytes = new Uint8Array(await f.arrayBuffer())
  let bin = ''
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000))
  return btoa(bin)
}

export function cardFillText(r: {
  ok?: boolean
  filled?: Record<string, boolean>
  unreachable?: string[]
  error?: string
}): string {
  const blocked = (r.unreachable || []).filter(Boolean)
  const behind = blocked.length
    ? ` The card box from ${blocked.join(', ')} is in a separate secure frame Neo can't reach. Type the card there yourself.`
    : ''
  if (!r.ok) {
    if (blocked.length) return `Couldn't fill the card.${behind}`
    if (r.error === 'not_a_card') return 'That vault entry is not a card.'
    return "Couldn't find the card fields on this page."
  }
  const f = r.filled || {}
  const missed = (['number', 'exp', 'cvc'] as const).filter(k => !f[k])
  const names: Record<string, string> = { number: 'card number', exp: 'expiry', cvc: 'security code' }
  const left = missed.length ? ` Fill the ${missed.map(k => names[k]).join(' and ')} on the page.` : ''
  return `Card filled. Check it, then place the order yourself.${left}${behind}`
}

type SaveState = { stage: 'idle' | 'pending' | 'ok' | 'refused' | 'error'; msg: string }
const SAVE_WATCHDOG_MS = 35_000

/** What the pane says after the server answers an "I'm signed in" tap. */
export function savedOutcome(m: Record<string, unknown>, force: { current: boolean }): SaveState {
  if (m.ok) {
    force.current = false
    if (m.posted === false) {
      return { stage: 'error', msg: 'Signed in and saved, but Neo could not post to this thread. Tell Neo to continue.' }
    }
    return {
      stage: 'ok',
      msg: m.posted ? 'Signed in and saved. Neo is picking the task back up.' : 'Signed in and saved. Neo can use this sign-in now.',
    }
  }
  if (m.msg) return { stage: 'error', msg: String(m.msg) }
  if (m.can_force && !force.current) {
    force.current = true
    return {
      stage: 'refused',
      msg: "Neo's check still sees a sign-in page. If you can see you're signed in, tap I'm signed in again to save it anyway.",
    }
  }
  const missing = Array.isArray(m.missing) && m.missing.length ? ` (missing: ${m.missing.join(', ')})` : ''
  return { stage: 'refused', msg: `Not signed in yet${missing}. Finish on the page, then tap I'm signed in.` }
}

export function BrowserPane({
  task,
  url,
  onClose,
  platform = 'web',
  runtime: openerRuntime = 'auto',
  cs = '',
  takeover = false,
  vm: openerVm = '',
  tab: openerTab = '',
  newTab = false,
  standalone = false,
  onPopOut,
  onDock,
  expanded = false,
  onToggleExpand,
}: {
  task: number
  url: string
  onClose: () => void
  /** "web" for a link; a CONNECT_CARD platform when the card opened its
   *  sign-in on the side. Same engine, same session, same device choice as
   *  the card (P0b: "this should be the same thing as the browser
   *  control card ... just another option to open it on the side"). */
  platform?: string
  /** Where the pane STARTS (the card's remembered runtime, or automatic).
   *  The pane's own picker can move it (Avery: "why
   *  cant i choose what device's browser I am on? I dont want to be on the
   *  Neo server") — this reverses one task's read-only bar. */
  runtime?: string
  /** Connect-wizard session id (the card follows the sign-in through it). */
  cs?: string
  /** Take the live tab over from another window of this session (pop-out /
   *  pop-in): the page, its typed text and its history come along. */
  takeover?: boolean
  /** Open on this home VM's tab (device id): a `runtime: "home_vm"` card. */
  vm?: string
  /** Attach the first connect to this thread tab (the worker's). */
  tab?: string
  /** A link clicked in the thread: the first connect opens a NEW
   *  tab and never navigates the thread's current one (the agent's). */
  newTab?: boolean
  /** Rendered full-window on /app/browser (popped out) rather than docked. */
  standalone?: boolean
  /** Docked: move this same pane into its own window. */
  onPopOut?: (currentUrl: string) => void
  /** Popped out: move it back to the side of the thread. */
  onDock?: (currentUrl: string) => void
  /** Full screen: the dock covers the window and the
   *  live frame is fitted to the space left under the toolbar. */
  expanded?: boolean
  onToggleExpand?: () => void
}) {
  const web = platform === 'web'
  // The pane's device: starts at the opener's pick; the picker changes it,
  // which reconnects the socket with the new runtime (an explicit pick is
  // recorded server-side by _record_device_pick, so a reload keeps it).
  const [runtime, setRuntime] = useState(openerRuntime)
  useEffect(() => setRuntime(openerRuntime), [openerRuntime])
  const { devices, loaded: devicesLoaded } = useRuntimeDevices()
  // Takeover is one shot: the first connect (and "Bring it back here").
  // A plain reconnect after a dropped socket re-adopts the parked tab.
  const takeoverNext = useRef(takeover)
  const tabNext = useRef(openerTab)
  // One shot too: only the FIRST connect opens a new tab; a
  // reconnect re-adopts that new tab, it must not open yet another one.
  const newTabNext = useRef(newTab && !openerTab)
  const wsRef = useRef<WebSocket | null>(null)
  const imgRef = useRef<HTMLImageElement | null>(null)
  const kbRef = useRef<HTMLInputElement | null>(null)
  // Paste: the visible long-press field, shown only when the
  // clipboard can't be read directly (lib/panePaste).
  const pasteRef = useRef<HTMLInputElement | null>(null)
  const [pasteField, setPasteField] = useState(false)
  // Copy OUT: what the page copied, offered to this device. The
  // text lives in a ref, never in rendered state, and is dropped once copied
  // or when the offer expires. `copyOffer` is only what the bar shows.
  const copyText = useRef<string>('')
  const copyTimer = useRef<number | undefined>(undefined)
  const [copyOffer, setCopyOffer] = useState<{ what: string; done: boolean; vm?: boolean } | null>(null)
  // The page in the pane opened a file chooser (user sweep, #3).
  // The native dialog would open on the machine running the browser, which
  // nobody is looking at, so the person picks on THIS device and the bytes
  // ride the socket back ({t:'files'}).
  const [fileAsk, setFileAsk] = useState<{ multiple: boolean; maxBytes: number; note: string; busy: boolean } | null>(null)
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const wrapRef = useRef<HTMLDivElement | null>(null)
  // The typing field is still focused when the pane goes away (its controls
  // keep focus on purpose). Blur it while it is still in the page, or iOS
  // keeps an editing session alive that eats every later long-press on a
  // thread link (lib/releaseFocus.ts).
  const sectionRef = useRef<HTMLElement | null>(null)
  useLayoutEffect(() => {
    const el = sectionRef.current
    return () => releaseFocusWithin(el)
  }, [])
  const [fitBox, setFitBox] = useState<{ w: number; h: number } | null>(null)
  // The home VM as another tab: only the requester's own VMs list.
  const homeVms = useHomeVms(platform === 'web')
  const [vmTab, setVmTab] = useState<string | null>(openerVm || null)
  const activeVm = vmTab ? homeVms.find(v => v.device_id === vmTab) ?? null : null
  // Every browser Neo drives for this person: other threads'
  // tabs, app runs' tabs and popups on their devices, VMs, sandbox runs.
  const { surfaces, refresh: refreshSurfaces } = useBrowserSurfaces(task, web)
  // A pick on ANOTHER device reconnects the socket there bound to that tab
  // (?tab=); an app run's tab opens read-only (Neo holds the wheel).
  const pendingTab = useRef<string | null>(null)
  const watchNext = useRef(false)
  // The VM tab's controls ("All controllable by browser session
  // pane"): while it is the active tab, this toolbar drives the VM.
  const vmCtl = useRef<VmCtl | null>(null)
  const [vmAddr, setVmAddr] = useState('')
  const vmSetOnly = useRef(false)
  const [aspect, setAspect] = useState(0)
  useEffect(() => {
    const el = wrapRef.current
    if (!expanded || !el || typeof ResizeObserver === 'undefined') {
      setFitBox(null)
      return
    }
    const ro = new ResizeObserver(() => setFitBox({ w: el.clientWidth, h: el.clientHeight }))
    ro.observe(el)
    setFitBox({ w: el.clientWidth, h: el.clientHeight })
    return () => ro.disconnect()
  }, [expanded])
  // The phone keyboard (P1b). `typing` = the hidden input has
  // focus with a keyboard up: the vault folds away, the frame scrolls inside
  // the visible band, and Done / Next field show.
  const kb = usePaneKeyboard()
  // Phone width: the pane is the whole screen, so its explanatory notes
  // collapse.
  const [narrow, setNarrow] = useState(
    () => typeof window !== 'undefined' && !!window.matchMedia?.(NARROW_QUERY).matches,
  )
  useEffect(() => {
    const mq = window.matchMedia?.(NARROW_QUERY)
    if (!mq) return
    const on = () => setNarrow(mq.matches)
    on()
    mq.addEventListener?.('change', on)
    return () => mq.removeEventListener?.('change', on)
  }, [])
  const typing = kb.typing
  // The remote page reported an editable field focused ({t:'kb'}).
  const fieldFocused = useRef(false)
  const [frame, setFrame] = useState<string>('')
  // The thread's tabs: a strip shows when it owns more than one.
  const [tabs, setTabs] = useState<PaneTab[]>([])
  // The last tab NEO closed: "Neo closed <host> ... Reopen".
  const [gone, setGone] = useState<PaneGone | null>(null)
  // Reopen: the next connect opens this url in a NEW tab (one shot).
  const reopenUrl = useRef('')
  const [status, setStatus] = useState<Status>({ kind: 'connecting' })
  const [where, setWhere] = useState<Where>({ where: '', device: '' })
  const [cur, setCur] = useState(url)
  const [addr, setAddr] = useState(url)
  const [editing, setEditing] = useState(false)
  const [nav, setNav] = useState({ back: false, fwd: false })
  const [attempt, setAttempt] = useState(0)
  const lastMove = useRef(0)
  const [vaultOpen, setVaultOpen] = useState(false)
  const [vaultNote, setVaultNote] = useState('')
  // "I'm signed in": the tap's own visible outcome. It used to
  // write into vaultNote, which only renders inside the CLOSED vault panel,
  // so the tap looked like it did nothing.
  const [save, setSave] = useState<SaveState>({ stage: 'idle', msg: '' })
  // The server's "can't tell you're signed in" check refuses ONCE; the next
  // tap is the human who can see the page overriding it (same contract as
  // the standalone sign-in page, neo/web/static/browser_session.js).
  const saveForce = useRef(false)
  const saveTimer = useRef<number | undefined>(undefined)
  // A server notice ("Mac mini is offline, using MacBook Air.") stays until
  // dismissed: a silent device switch is what this exists to prevent.
  const [notice, setNotice] = useState('')
  // The device isn't drawing frames: its OWN slot, persistent,
  // never replaced by a transient "Auto: ..." notice. Fed by the status poll
  // (frames_stalled) and by a streamed notice flagged `stall`; a live frame
  // clears it.
  const [stall, setStall] = useState<PaneStall | null>(null)
  const [payment, setPayment] = useState<PaymentState | null>(null)
  const [cardOpen, setCardOpen] = useState(false)
  const [cardNote, setCardNote] = useState('')
  // The tab moved to another window ("open on its own"): don't auto-
  // reconnect and grab it back — the Reconnect button is the way home.
  const movedAway = useRef(false)
  // The wheel starts where this pane last left it (lastControl), never at a
  // blanket "you": a remount or a reconnect is not a human taking over.
  const [control, setControlState] = useState<Driver>(() => lastControl(task, platform))
  const controlRef = useRef<Driver>(control)
  controlRef.current = control
  const setControl = useCallback(
    (who: Driver) => {
      setControlState(who)
      rememberControl(task, platform, who)
    },
    [task, platform],
  )
  const [driverAsk, setDriverAsk] = useState('')
  const [neoDoing, setNeoDoing] = useState('')
  const [login, setLogin] = useState<LoginState | null>(null)
  const [signin, setSignin] = useState<SignIn>(null)
  const [codeChoices, setCodeChoices] = useState<VaultEntry[] | null>(null)
  const signinEntry = useRef<VaultEntry | null>(null)
  const otpPending = useRef(false)
  const { entries, err: vaultErr, update: updateEntry, reload: reloadVault } = useVaultEntries(true)
  const [credOffer, setCredOffer] = useState<CredOffer | null>(null)
  const [credSaved, setCredSaved] = useState<CredSaved | null>(null)
  // The save bar's "Details" view: the matched entry, or a new
  // one prefilled from the capture. The eye on the pending password asks the
  // server over THIS socket (cred_peek); nothing secret rides on the offer.
  const [credDetail, setCredDetail] = useState(false)
  const peekWait = useRef<{ id: string; resolve: (p: Proposed) => void; reject: (e: Error) => void } | null>(null)
  // "Use <entry> on <host> from now on?" after a login picked by hand on a
  // site it isn't saved for (Avery: "after I select the right
  // one, it should add it automatically... Or it could confirm with me").
  const [offerSite, setOfferSite] = useState<{ entry: VaultEntry; host: string; origin: string } | null>(null)
  const offerFor = (e: VaultEntry) => {
    const o = siteToOffer(e, curRef.current)
    setOfferSite(o ? { entry: e, ...o } : null)
  }
  const addSite = async () => {
    const o = offerSite
    setOfferSite(null)
    if (!o) return
    try {
      const r = await addVaultSite(o.entry.id, o.origin)
      if (r.entry) updateEntry(r.entry)
    } catch (x) {
      setVaultNote(String((x as Error)?.message || "Couldn't save that site."))
    }
  }
  const entriesRef = useRef<VaultEntry[] | null>(null)
  entriesRef.current = entries
  const curRef = useRef(cur)
  curRef.current = cur
  const autoTries = useRef(0)

  // iOS resume: backgrounding Safari kills the socket. When
  // the app comes back, reconnect without a tap — the server re-adopts the
  // parked tab, typed form and all.
  useEffect(() => {
    const resume = () => {
      if (document.visibilityState !== 'visible') return
      const ws = wsRef.current
      if (movedAway.current) return
      if (!ws || ws.readyState === WebSocket.CLOSED || ws.readyState === WebSocket.CLOSING) {
        autoTries.current = 0
        setAttempt(a => a + 1)
      }
    }
    document.addEventListener('visibilitychange', resume)
    window.addEventListener('pageshow', resume)
    return () => {
      document.removeEventListener('visibilitychange', resume)
      window.removeEventListener('pageshow', resume)
    }
  }, [])
  // An explicit close tears the browser down now; anything else parks it.
  const closePane = () => {
    send({ t: 'close' })
    onClose()
  }

  // A save-prompt answer tapped while the socket is down (the phone just
  // came back from the background and is still reconnecting) waits for the
  // next socket instead of vanishing: the server keeps the PANE's offer
  // across the reconnect, so the tap still lands.
  // One queued answer per (kind, offer): two taps during the reconnect gap
  // used to flush as two cred_replys, and the second came back "expired"
  // over the first one's success.
  const credQueue = useRef<Record<string, unknown>[]>([])
  // Offers this pane has seen saved, and the one on screen now: an error
  // for an id that already saved (or is not the shown one) is a stale
  // duplicate and must not replace what the human sees.
  const credDone = useRef<Set<string>>(new Set())
  const credShown = useRef<string | null>(null)
  const send = useCallback((m: Record<string, unknown>) => {
    const ws = wsRef.current
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(m))
    else if (typeof m.t === 'string' && m.t.startsWith('cred_') && m.t !== 'cred_peek') {
      const same = (q: Record<string, unknown>) => q.t === m.t && m.id != null && q.id === m.id
      credQueue.current = [...credQueue.current.filter(q => !same(q)).slice(-4), m]
    }
  }, [])
  const sendFiles = useCallback(
    async (list: File[]) => {
      const max = fileAsk?.maxBytes || 10 * 1024 * 1024
      const total = list.reduce((n, f) => n + f.size, 0)
      if (total > max) {
        setFileAsk(f => (f ? { ...f, note: fileErrorText('too_large') } : f))
        return
      }
      setFileAsk(f => (f ? { ...f, busy: true, note: '' } : f))
      try {
        const files = await Promise.all(
          list.map(async f => ({ name: f.name, mime: f.type || 'application/octet-stream', b64: await fileToBase64(f) })),
        )
        send({ t: 'files', files })
      } catch {
        setFileAsk(f => (f ? { ...f, busy: false, note: fileErrorText('bad_file') } : f))
      }
    },
    [fileAsk, send],
  )
  // Human input while Neo holds the wheel is dropped (the server drops it
  // too) — a stray tap must not fight a running turn.
  const sendInput = useCallback(
    (m: Record<string, unknown>) => {
      if (controlRef.current !== 'neo') send(m)
    },
    [send],
  )
  // Scrolling only moves the VIEW, never a field or a button, so a swipe
  // reaches the page even while Neo drives (on a phone
  // the sign-in page could not be scrolled at all with Neo at the wheel).
  // The server lets 'wheel' through for the same reason.
  const sendScroll = send

  // Lift the focused remote field above the keyboard: tell the server what
  // fraction of the frame is still visible; it scrolls the field into the
  // top third of that band. Only with a keyboard really up — on a desktop a
  // click must never jump the page.
  const reveal = useCallback(() => {
    const k = readPaneKeyboard()
    const img = imgRef.current
    if (!k.typing || !img) return
    const wrap = wrapRef.current
    if (wrap) wrap.scrollTop = 0
    const r = img.getBoundingClientRect()
    const wb = wrap ? wrap.getBoundingClientRect().bottom : Infinity
    const bottom = Math.min(k.top + k.h, wb || Infinity)
    sendInput({ t: 'reveal', vis: visibleFraction({ top: r.top, height: r.height }, bottom) })
  }, [sendInput])

  const sendCode = useCallback(
    async (e: VaultEntry | null) => {
      const pending = otpPending.current
      otpPending.current = false
      setCodeChoices(null)
      if (!e) {
        if (pending) send({ t: 'vault_otp', code: '' })
        return
      }
      try {
        const r = await fetchVaultOtp(e.id)
        if (pending) send({ t: 'vault_otp', code: r.code })
        else {
          send({ t: 'txt', v: r.code })
          setVaultNote(`Code typed (good for ${r.expires_in}s). Press Verify on the page.`)
        }
      } catch (x) {
        if (pending) send({ t: 'vault_otp', code: '' })
        setVaultNote(String((x as Error)?.message || "Couldn't get a code."))
      }
    },
    [send],
  )

  // The status poll: GET /api/browser-pane/<task> knows when the
  // pane's device isn't drawing, and which other device is. Only while the
  // page is visible and the pane is on a browser tab (not the home VM).
  useEffect(() => {
    if (!task || vmTab) {
      setStall(null)
      return
    }
    let alive = true
    let ctl: AbortController | null = null
    const tick = async () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      ctl?.abort()
      ctl = new AbortController()
      const st = await fetchPaneStall(task, ctl.signal)
      if (alive) setStall(st)
    }
    void tick()
    const id = window.setInterval(() => void tick(), STALL_POLL_MS)
    return () => {
      alive = false
      window.clearInterval(id)
      ctl?.abort()
    }
  }, [task, vmTab, runtime])

  // The thread's code card (OtpCard) types through THIS pane: one fill path
  // for the key button and the card.
  useEffect(
    () =>
      onTypeCodeRequest(async entryId => {
        const ws = wsRef.current
        if (!ws || ws.readyState !== WebSocket.OPEN) {
          return { ok: false, note: 'The browser is not connected yet. Try again in a moment.' }
        }
        const pending = otpPending.current
        otpPending.current = false
        setCodeChoices(null)
        const r = await fetchVaultOtp(entryId)
        if (pending) send({ t: 'vault_otp', code: r.code })
        else send({ t: 'txt', v: r.code })
        setVaultNote(`Code typed from your code card (good for ${r.expires_in}s).`)
        return { ok: true, note: 'Typed into the browser.' }
      }),
    [send],
  )

  const onOtpWanted = useCallback(() => {
    otpPending.current = true
    const src = otpSource(signinEntry.current, entriesRef.current || [], curRef.current)
    if (!src) void sendCode(null)
    else if ('entry' in src) void sendCode(src.entry)
    else {
      setCodeChoices(src.choices)
      setVaultOpen(true)
    }
  }, [sendCode])
  const onOtpWantedRef = useRef(onOtpWanted)
  onOtpWantedRef.current = onOtpWanted

  const signIn = async (e: VaultEntry) => {
    setVaultOpen(false)
    setVaultNote('')
    signinEntry.current = e
    offerFor(e)
    rememberLastUsed(siteFamily(curRef.current) || siteFamily(e.url || ''), e.id)
    setSignin({ stage: 'start', ok: true, msg: 'Signing in…' })
    if (task > 0 && e.kind !== 'card') {
      // Pane Pilot: the server runs the WHOLE login itself (no secret comes
      // to this browser) and narrates it as signin_result lines.
      try {
        await runPanePilot(task, { vault_entry_id: e.id, platform })
        return
      } catch (x) {
        // 422 = it stopped and already said why on the socket; only a missing
        // pilot (an older server, no task pane) falls back to the old path.
        const st = x instanceof ApiError ? x.status : 0
        if (st !== 404 && st !== 405) return
      }
    }
    try {
      const r = await revealVaultEntry(e.id)
      send({ t: 'vault_signin', username: r.entry.username || '', password: r.entry.password || '' })
    } catch (x) {
      setSignin({ stage: 'error', ok: false, msg: String((x as Error)?.message || "Couldn't read that entry.") })
    }
  }
  const fillOnly = async (e: VaultEntry) => {
    setVaultNote('Filling…')
    offerFor(e)
    rememberLastUsed(siteFamily(curRef.current), e.id)
    try {
      const r = await revealVaultEntry(e.id)
      send({ t: 'vault_fill', username: r.entry.username || '', password: r.entry.password || '' })
    } catch (x) {
      setVaultNote(String((x as Error)?.message || "Couldn't read that entry."))
    }
  }
  // "All browsers": show the picked surface in THIS pane.
  const pickSurface = async (s: Surface) => {
    if (s.runtime === 'home_vm') {
      if (s.device_id && homeVms.some(v => v.device_id === s.device_id)) setVmTab(s.device_id)
      return
    }
    if (s.type !== 'tab' || !s.id) return
    const r = await attachSurface(task, s)
    if (!r.ok) {
      setStatus({ kind: 'error', msg: `Couldn't open that browser: ${r.error || 'refused'}`, retry: true })
      return
    }
    if (vmTab) setVmTab(null)
    forgetFrame(task, platform)
    const watch = watchOnly(s)
    if (where.dev && where.dev === surfaceDev(s) && wsRef.current?.readyState === WebSocket.OPEN) {
      send({ t: 'switch_tab', id: s.id })
      if (watch) setDriver('neo')
    } else {
      pendingTab.current = s.id
      watchNext.current = watch
      setRuntime(surfaceRuntime(s))
      setAttempt(a => a + 1)
    }
    refreshSurfaces()
  }
  const setDriver = (who: Driver) => {
    setControl(who)
    if (who === 'neo') setDriverAsk('')
    send({ t: 'control', who })
  }

  useEffect(() => {
    setStatus({ kind: 'connecting' })
    // Instant open: paint the last frame this pane showed ON
    // THIS DEVICE while the socket re-attaches; live frames replace it.
    // A device switch drops everything the old device owned at
    // once: its frame, back/forward and tab strip are not this one's.
    setFrame(cachedFrame(task, platform, runtime))
    setTabs([])
    setNav({ back: false, fwd: false })
    setWhere({ where: '', device: '' })
    let liveDev = ''
    const proto = window.location.protocol === 'https:' ? 'wss' : 'ws'
    setLogin(null)
    // Keep the wheel as last known until the server's "ready" names it. This
    // reset to 'you' on every (re)connect painted "You're driving" whenever
    // the socket came back — e.g. after Neo opened a tab on the bridge and
    // the relay dropped — although the human had done nothing.
    setControlState(lastControl(task, platform))
    movedAway.current = false
    setPayment(null)
    const qs = new URLSearchParams({ runtime })
    if (task > 0) qs.set('task', String(task))
    if (web) qs.set('url', reopenUrl.current || url)
    if (reopenUrl.current && web) {
      newTabNext.current = true
      reopenUrl.current = ''
    }
    if (cs) qs.set('cs', cs)
    if (pendingTab.current) {
      qs.set('tab', pendingTab.current)
      pendingTab.current = null
    }
    if (newTabNext.current && web) {
      qs.set('newtab', '1')
      newTabNext.current = false
    }
    if (takeoverNext.current) {
      qs.set('takeover', '1')
      takeoverNext.current = false
    }
    if (tabNext.current) {
      // One shot: the FIRST connect lands on the worker's tab;
      // a later reconnect is this pane's own session (the user may have
      // switched tabs since), which the server parks and re-adopts.
      qs.set('tab', tabNext.current)
      tabNext.current = ''
    }
    const ws = new WebSocket(
      `${proto}://${window.location.host}/ws/browser-session/${encodeURIComponent(platform)}?${qs.toString()}`,
    )
    wsRef.current = ws
    let ping = 0
    ws.onopen = () => {
      ping = window.setInterval(() => send({ t: 'ping' }), 10_000)
      const queued = credQueue.current
      credQueue.current = []
      for (const m of queued) ws.send(JSON.stringify(m))
    }
    ws.onmessage = ev => {
      let m: Record<string, unknown>
      try {
        m = JSON.parse(String(ev.data))
      } catch {
        return
      }
      switch (m.t) {
        case 'frame': {
          const f = `data:image/jpeg;base64,${String(m.data || '')}`
          setFrame(f)
          if (m.cached) break // the server's last frame: not live yet
          setStall(null) // it draws again
          rememberFrame(task, platform, f, runtime)
          setStatus(s => (s.kind === 'live' ? s : { kind: 'live' }))
          break
        }
        case 'tabs':
          setTabs(tabsForDevice(m, liveDev || String(m.dev || '')))
          setGone(parseGone(task, m))
          break
        case 'ready':
          autoTries.current = 0
          setStatus({ kind: 'live' })
          liveDev = String(m.dev || '')
          setWhere({
            where: (m.where as Where['where']) || '',
            device: String(m.device || ''),
            dev: liveDev,
          })
          if (m.url) setCur(String(m.url))
          setControl(m.control === 'neo' ? 'neo' : 'you')
          if (watchNext.current) {
            // Opened from "All browsers" on a tab an app run is driving:
            // watch, don't steer. Take over hands the wheel back.
            watchNext.current = false
            setControl('neo')
            ws.send(JSON.stringify({ t: 'control', who: 'neo' }))
          }
          break
        case 'url':
          if (m.url) setCur(String(m.url))
          break
        case 'nav':
          if (m.url) setCur(String(m.url))
          setNav({ back: Boolean(m.can_back), fwd: Boolean(m.can_fwd) })
          break
        case 'elsewhere':
          movedAway.current = true
          setStatus({ kind: 'error', msg: String(m.msg || 'This browser is open in another window now.'), retry: true })
          break
        case 'saved':
          window.clearTimeout(saveTimer.current)
          setSave(savedOutcome(m, saveForce))
          // The card in the thread re-checks its status (same signal the
          // popup's finish page posts), so it flips to Connected.
          if (m.ok) {
            const done = { type: 'echo-connect-done', slug: platform }
            window.postMessage(done, window.location.origin)
            // Popped out: the card lives in the opener's thread.
            try {
              if (window.opener && window.opener !== window) window.opener.postMessage(done, window.location.origin)
            } catch {
              /* opener gone */
            }
          }
          break
        case 'file_chooser':
          setFileAsk({
            multiple: Boolean(m.multiple),
            maxBytes: Number(m.max_bytes) || 10 * 1024 * 1024,
            note: '',
            busy: false,
          })
          break
        case 'files_result':
          if (m.ok) {
            const names = Array.isArray(m.names) ? m.names.map(String) : []
            setFileAsk(null)
            setNotice(`Uploaded ${names.join(', ') || 'your file'} to the page.`)
          } else {
            setFileAsk(f => (f ? { ...f, busy: false, note: fileErrorText(String(m.error || '')) } : f))
          }
          break
        case 'notice':
          if (!m.msg) break
          if (m.stall) setStall(s => ({ msg: String(m.msg), alt: s?.alt ?? null }))
          else setNotice(String(m.msg))
          break
        case 'payment':
          setPayment({
            has: Boolean(m.has),
            fields: Array.isArray(m.fields) ? m.fields.map(String) : [],
            unreachable: Array.isArray(m.unreachable) ? m.unreachable.map(String) : [],
          })
          if (!m.has) setCardOpen(false)
          break
        case 'card_fill_result':
          setCardOpen(false)
          setCardNote(cardFillText(m as Parameters<typeof cardFillText>[0]))
          break
        case 'busy':
        case 'error':
          setStatus({
            kind: 'error',
            msg: String(m.msg || 'The browser stopped.'),
            retry: m.retry !== false || m.t === 'busy',
          })
          break
        case 'fill_result':
          setVaultNote(
            !m.ok
              ? "Couldn't find a sign-in field on this page. Tap the field, then try again."
              : m.filled_username && !m.filled_password
                ? 'Username filled. Press Next on the page.'
                : 'Filled. Press Sign in on the page.',
          )
          break
        case 'login':
          setLogin({
            user: Boolean(m.user),
            pass: Boolean(m.pass),
            otp: Boolean(m.otp),
            chooser: Boolean(m.chooser),
          })
          break
        case 'signin_result': {
          const stage = String(m.stage || '')
          setSignin({ stage, ok: m.ok !== false, msg: String(m.msg || '') || STAGE_TEXT[stage] || '' })
          break
        }
        case 'otp_wanted':
          setSignin({ stage: 'otp_wanted', ok: true, msg: STAGE_TEXT.otp_wanted })
          onOtpWantedRef.current()
          break
        case 'control':
          setControl(m.who === 'neo' ? 'neo' : 'you')
          if (m.who === 'neo') setDriverAsk('')
          else setNeoDoing('')
          break
        case 'control_request':
          setDriverAsk(String(m.why || '') || '1')
          break
        case 'driver':
          setNeoDoing(String(m.what || ''))
          break
        case 'kb':
          fieldFocused.current = m.on === true
          // The keyboard is still animating in; reveal once it has settled
          // (the typing effect below reveals again if it arrives later).
          if (m.on === true) window.setTimeout(reveal, 350)
          break
        case 'cred_offer':
          if (m.action === 'saved') {
            // Capture ran and this exact password is already stored: say so
            // (not an offer; nothing to confirm).
            setCredOffer(null)
            setCredSaved({ ok: true, action: 'saved', already: true, label: String(m.label || ''), host: String(m.host || '') })
            break
          }
          credShown.current = String(m.id || '')
          setCredSaved(null)
          setCredOffer({
            id: String(m.id || ''),
            action: (m.action as CredOffer['action']) || 'save',
            host: String(m.host || ''),
            username: String(m.username || ''),
            label: String(m.label || ''),
            new_password: m.new_password === true,
            with_totp: m.with_totp === true,
            entry_id: m.entry_id != null ? String(m.entry_id) : null,
          })
          setCredDetail(false)
          break
        case 'cred_peek': {
          const w = peekWait.current
          if (w && w.id === m.id) {
            peekWait.current = null
            if (m.ok) w.resolve({ password: (m.password as string) || undefined, totp_secret: (m.totp_secret as string) || undefined })
            else w.reject(new Error('That prompt expired. Submit the form again to get a new one.'))
          }
          break
        }
        case 'cred_saved': {
          const sid = m.id != null ? String(m.id) : ''
          if (sid && (credDone.current.has(sid) || (!m.ok && credShown.current !== sid))) {
            // A repeat answer to a prompt already settled: what is on
            // screen (e.g. "Saved to the vault as ...") stays.
            setCredOffer(o => (o && o.id === sid ? null : o))
            break
          }
          if (sid && m.ok) credDone.current.add(sid)
          if (credShown.current === sid) credShown.current = null
          setCredOffer(o => (o && o.id === m.id ? null : o))
          setCredDetail(false)
          setCredSaved(m as unknown as CredSaved)
          if (m.ok && m.choice === 'save') reloadVault()
          break
        }
        case 'cred_none':
          // The server holds no prompt for this pane any more: a Save bar
          // still on screen could only ever answer "expired".
          credShown.current = null
          setCredOffer(null)
          setCredDetail(false)
          break
        case 'cred_undone':
          if (m.ok && m.id != null) credDone.current.delete(String(m.id))
          setCredSaved(m.ok ? null : { ok: false, error: 'expired' })
          if (m.ok) reloadVault()
          break
        case 'clipboard': {
          const text = typeof m.text === 'string' ? m.text : ''
          if (!text) break
          offerCopy(text, false)
          break
        }
        case 'nav_error':
          setStatus({ kind: 'error', msg: String(m.message || ''), retry: false })
          window.setTimeout(() => setStatus({ kind: 'live' }), 3000)
          break
        default:
          break
      }
    }
    ws.onclose = () => {
      window.clearInterval(ping)
      if (wsRef.current !== ws) return
      window.clearTimeout(saveTimer.current)
      setSave(s =>
        s.stage === 'pending'
          ? { stage: 'error', msg: "The browser connection dropped before Neo answered. Tap I'm signed in again once it reconnects." }
          : s,
      )
      if (movedAway.current) return
      // A dropped socket is NOT a closed browser: the server parks a dropped
      // pane for hours. Reconnect on our own — at once when the
      // page is visible, otherwise on resume (visibilitychange/pageshow).
      if (document.visibilityState === 'visible' && autoTries.current < 3) {
        autoTries.current += 1
        setStatus({ kind: 'connecting' })
        window.setTimeout(() => {
          if (wsRef.current === ws) setAttempt(a => a + 1)
        }, 800 * autoTries.current)
        return
      }
      setStatus(s => (s.kind === 'error' ? s : { kind: 'closed' }))
    }
    return () => {
      window.clearInterval(ping)
      wsRef.current = null
      try {
        ws.close()
      } catch {
        /* already closed */
      }
    }
  }, [url, task, attempt, send, runtime, platform, web, reveal, cs, setControl])

  // A finished sign-in line fades; a failure stays until the next action.
  useEffect(() => {
    if (signin?.stage !== 'done') return
    const t = window.setTimeout(() => setSignin(null), 5000)
    return () => window.clearTimeout(t)
  }, [signin])

  const lastId = lastUsed(siteFamily(cur))
  const best = bestSignIn(entries || [], cur, lastId)
  const busySignin = !!signin && signin.ok && signin.stage !== 'done'
  const showBar = signInBarVisible(login, best, busySignin) && control === 'you'

  useEffect(() => {
    if (!editing) setAddr(cur)
  }, [cur, editing])

  // The keyboard finished rising (or resized: iPad split / floating) while a
  // remote field is focused: lift the field into what is still visible.
  useEffect(() => {
    if (!typing || !fieldFocused.current) return
    const t = window.setTimeout(reveal, 60)
    return () => window.clearTimeout(t)
  }, [typing, kb.h, kb.top, reveal])

  // Keep the hidden input focused when these are pressed (blurring it would
  // drop the keyboard mid-form).
  const keepFocus = (e: React.SyntheticEvent) => e.preventDefault()
  const doneTyping = () => {
    fieldFocused.current = false
    setPasteField(false)
    kbRef.current?.blur()
    pasteRef.current?.blur()
    if (activeVm) {
      const a = document.activeElement as HTMLElement | null
      if (a?.hasAttribute('data-pane-kb')) a.blur()
      return
    }
    sendInput({ t: 'kb_done' })
  }
  // PASTE (Avery on iPhone: "How come I can't paste?").
  // Pasted text goes to the page as ONE text input, the keyboard's own
  // message. It is often a password or a code: never logged or kept.
  const sendPaste = (raw: string | null | undefined) => {
    const v = cleanPaste(raw)
    if (!v) return
    // The VM tab: through the VM's own clipboard, then ctrl+v there.
    if (activeVm) void vmCtl.current?.paste(v, vmSetOnly.current)
    else sendInput({ t: 'txt', v })
    vmSetOnly.current = false
  }
  // A real paste event (Cmd/Ctrl+V, the iOS edit menu, the long-press
  // field): take the text from the event and cancel the default insert, so
  // onInput never sees it and nothing is sent twice.
  const onPaste = (e: React.ClipboardEvent<HTMLInputElement>) => {
    e.preventDefault()
    const d = e.clipboardData
    sendPaste(d ? d.getData('text/plain') || d.getData('text') : '')
    e.currentTarget.value = ''
    if (e.currentTarget === pasteRef.current) {
      setPasteField(false)
      if (activeVm) vmCtl.current?.focusKeyboard()
      else kbRef.current?.focus({ preventScroll: true })
    }
  }
  // The Paste button: readText must start INSIDE the tap (iOS honours it only
  // with the gesture's activation) — readClipboard calls it synchronously.
  // Unavailable / denied / empty: a visible field to long-press instead.
  // "Copy to this device": the write must start inside the tap (iOS).
  // Text copied somewhere this device's clipboard could not be written from
  // directly (the page's copy event; the VM when the browser refused).
  function offerCopy(text: string, vm: boolean) {
    copyText.current = text
    setCopyOffer({ what: describeCopy(text), done: false, vm })
    window.clearTimeout(copyTimer.current)
    copyTimer.current = window.setTimeout(() => {
      copyText.current = ''
      setCopyOffer(null)
    }, COPY_OFFER_MS)
  }
  const copyToDevice = () => {
    const text = copyText.current
    if (!text) {
      setCopyOffer(null)
      return
    }
    void writeClipboard(text).then(ok => {
      if (!ok) return
      copyText.current = ''
      setCopyOffer(o => (o ? { ...o, done: true } : o))
      window.clearTimeout(copyTimer.current)
      copyTimer.current = window.setTimeout(() => setCopyOffer(null), 2500)
    })
  }
  const dismissCopy = () => {
    copyText.current = ''
    window.clearTimeout(copyTimer.current)
    setCopyOffer(null)
  }
  useEffect(() => () => window.clearTimeout(copyTimer.current), [])
  useEffect(() => () => window.clearTimeout(saveTimer.current), [])
  const saveSignIn = () => {
    const ws = wsRef.current
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      setSave({
        stage: 'error',
        msg: "The browser isn't connected right now, so Neo can't check your sign-in. Wait for it to reconnect, then tap again.",
      })
      return
    }
    ws.send(JSON.stringify({ t: 'save', force: saveForce.current }))
    setSave({ stage: 'pending', msg: 'Checking your sign-in…' })
    window.clearTimeout(saveTimer.current)
    // The server's check loads the site's account page (20s timeout plus a
    // settle) before it answers: outlast that, never wait forever.
    saveTimer.current = window.setTimeout(() => {
      setSave(s =>
        s.stage === 'pending'
          ? { stage: 'error', msg: "No answer from the browser after 35 seconds. Tap I'm signed in again." }
          : s,
      )
    }, SAVE_WATCHDOG_MS)
  }
  const pasteNow = (setOnly = false) => {
    vmSetOnly.current = setOnly && !!activeVm
    void readClipboard().then(t => {
      if (t) sendPaste(t)
      else setPasteField(true)
    })
  }
  // The VM tab's Copy: ctrl+c in the VM, then its clipboard to this device.
  // The device write starts inside this tap (iOS), in HomeVmView.copy.
  const copyFromVm = () => vmCtl.current?.copy()
  useEffect(() => {
    if (pasteField) pasteRef.current?.focus({ preventScroll: true })
  }, [pasteField])
  const nextField = () => {
    if (activeVm) {
      vmCtl.current?.key('Tab')
      return
    }
    sendInput({ t: 'key', k: 'Tab' })
    fieldFocused.current = true
    window.setTimeout(reveal, 150)
  }

  // Normalized (0..1) position of a pointer over the frame.
  const norm = (clientX: number, clientY: number) => {
    const r = imgRef.current?.getBoundingClientRect()
    if (!r || !r.width || !r.height) return null
    return {
      nx: Math.min(1, Math.max(0, (clientX - r.left) / r.width)),
      ny: Math.min(1, Math.max(0, (clientY - r.top) / r.height)),
    }
  }
  const scale = () => {
    const img = imgRef.current
    return img && img.naturalWidth ? img.getBoundingClientRect().width / img.naturalWidth : 1
  }

  // Mouse (desktop): press/release/move map 1:1.
  const onMouseDown = (e: React.MouseEvent) => {
    if (e.button !== 0) return
    const n = norm(e.clientX, e.clientY)
    if (!n) return
    e.preventDefault()
    kbRef.current?.focus({ preventScroll: true })
    const c = Math.min(3, Math.max(1, e.detail || 1))
    sendInput({ t: 'm', a: 'move', ...n })
    sendInput({ t: 'm', a: 'down', ...n, c })
  }
  const onMouseUp = (e: React.MouseEvent) => {
    if (e.button !== 0) return
    const n = norm(e.clientX, e.clientY)
    if (n) sendInput({ t: 'm', a: 'up', ...n, c: Math.min(3, Math.max(1, e.detail || 1)) })
  }
  const onMouseMove = (e: React.MouseEvent) => {
    const now = Date.now()
    if (now - lastMove.current < MOVE_THROTTLE_MS) return
    lastMove.current = now
    const n = norm(e.clientX, e.clientY)
    if (n) sendInput({ t: 'm', a: 'move', ...n })
  }
  const onWheel = (e: React.WheelEvent) => {
    // ctrl+wheel is a trackpad pinch: the native listener below zooms the
    // pane locally. It must never reach the remote page as a scroll.
    if (e.ctrlKey) return
    const n = norm(e.clientX, e.clientY)
    if (!n) return
    const sc = scale() || 1
    sendScroll({ t: 'wheel', ...n, dx: e.deltaX / sc, dy: e.deltaY / sc })
  }

  // Local zoom (Avery: "I can't zoom in on the pane anymore").
  // Two fingers pinch/pan the FRAME here; ctrl+wheel (a trackpad pinch) and
  // the toolbar's -/+/fit do the same. None of it is sent to the remote page.
  // norm() reads the img's on-screen (transformed) box, so taps while zoomed
  // still land on the right remote pixel.
  const [zoom, setZoomState] = useState<Zoom>(NO_ZOOM)
  const zoomRef = useRef<Zoom>(NO_ZOOM)
  const setZoom = (z: Zoom) => {
    zoomRef.current = z
    setZoomState(z)
  }
  // A client point in the frame's UNTRANSFORMED box, plus that box's size.
  const frameBox = (clientX: number, clientY: number) => {
    const r = imgRef.current?.getBoundingClientRect()
    if (!r || !r.width || !r.height) return null
    const z = zoomRef.current
    return { px: clientX - (r.left - z.x), py: clientY - (r.top - z.y), w: r.width / z.s, h: r.height / z.s }
  }
  const zoomBy = (factor: number, clientX?: number, clientY?: number) => {
    const r = imgRef.current?.getBoundingClientRect()
    if (!r) return
    const b = frameBox(clientX ?? r.left + r.width / 2, clientY ?? r.top + r.height / 2)
    if (b) setZoom(zoomAt(zoomRef.current, zoomRef.current.s * factor, b.px, b.py, b.w, b.h))
  }
  const zoomFit = () => setZoom(NO_ZOOM)
  const pinchRef = useRef<{
    z0: Zoom; d0: number; px: number; py: number; moved: boolean
  } | null>(null)
  const lastTwoTap = useRef(0)
  const twoFinger = (e: React.TouchEvent) => {
    const [a, b] = [e.touches[0], e.touches[1]]
    return {
      d: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY),
      mx: (a.clientX + b.clientX) / 2,
      my: (a.clientY + b.clientY) / 2,
    }
  }
  // Trackpad pinch arrives as ctrl+wheel (Chrome, Firefox) or gesture events
  // (Safari). React's wheel listener is passive, so preventDefault — which
  // stops the browser zooming the whole app — needs a native one.
  useEffect(() => {
    const el = wrapRef.current
    if (!el) return
    const onWheelNative = (e: WheelEvent) => {
      if (!e.ctrlKey) return
      e.preventDefault()
      zoomBy(Math.exp(-e.deltaY / 100), e.clientX, e.clientY)
    }
    let gBase = 1
    type GestureLike = Event & { scale?: number; clientX?: number; clientY?: number }
    const onGestureStart = (e: Event) => {
      e.preventDefault()
      gBase = zoomRef.current.s
    }
    const onGestureChange = (e: GestureLike) => {
      e.preventDefault()
      if (pinchRef.current || !e.scale) return // a touch pinch is already handling it
      zoomBy((gBase * e.scale) / zoomRef.current.s, e.clientX, e.clientY)
    }
    el.addEventListener('wheel', onWheelNative, { passive: false })
    el.addEventListener('gesturestart', onGestureStart)
    el.addEventListener('gesturechange', onGestureChange)
    return () => {
      el.removeEventListener('wheel', onWheelNative)
      el.removeEventListener('gesturestart', onGestureStart)
      el.removeEventListener('gesturechange', onGestureChange)
    }
    // zoomBy only reads refs; one listener for the pane's life.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // Touch (phone): a tap clicks, a one-finger drag scrolls the remote page.
  const lastTap = useRef<{ at: number; x: number; y: number } | null>(null)
  const touch = useRef<{ x: number; y: number; lx: number; ly: number; moved: boolean } | null>(null)
  const onTouchStart = (e: React.TouchEvent) => {
    if (e.touches.length === 2) {
      touch.current = null
      const f = twoFinger(e)
      const b = frameBox(f.mx, f.my)
      pinchRef.current = b ? { z0: zoomRef.current, d0: f.d, px: b.px, py: b.py, moved: false } : null
      return
    }
    if (e.touches.length !== 1) {
      touch.current = null
      pinchRef.current = null
      return
    }
    const t = e.touches[0]
    touch.current = { x: t.clientX, y: t.clientY, lx: t.clientX, ly: t.clientY, moved: false }
  }
  const onTouchMove = (e: React.TouchEvent) => {
    const p = pinchRef.current
    if (p && e.touches.length === 2) {
      const f = twoFinger(e)
      const b = frameBox(f.mx, f.my)
      if (!b) return
      if (!p.moved && Math.abs(f.d - p.d0) < 8 && Math.hypot(b.px - p.px, b.py - p.py) < 8) return
      p.moved = true
      // frameBox points are in the untransformed box, so the start and the
      // current midpoint compare directly whatever the zoom is now.
      setZoom(pinch(p.z0, p.d0, p.px, p.py, f.d, b.px, b.py, b.w, b.h))
      return
    }
    const s = touch.current
    if (!s || e.touches.length !== 1) return
    const t = e.touches[0]
    if (!s.moved && Math.hypot(t.clientX - s.x, t.clientY - s.y) < 8) return
    s.moved = true
    const n = norm(t.clientX, t.clientY)
    const sc = scale() || 1
    if (n) sendScroll({ t: 'wheel', ...n, dx: -(t.clientX - s.lx) / sc, dy: -(t.clientY - s.ly) / sc })
    s.lx = t.clientX
    s.ly = t.clientY
  }
  const onTouchEnd = (e: React.TouchEvent) => {
    const p = pinchRef.current
    if (p) {
      // First finger up ends the gesture; the other finger must not then
      // click or scroll (touch.current stays null until a fresh touchstart).
      pinchRef.current = null
      e.preventDefault()
      if (p.moved) return
      // Two-finger double tap: back to fit.
      const now = Date.now()
      if (now - lastTwoTap.current < DOUBLE_TAP_MS) {
        lastTwoTap.current = 0
        zoomFit()
      } else lastTwoTap.current = now
      return
    }
    const s = touch.current
    touch.current = null
    if (!s || s.moved) return
    const n = norm(s.x, s.y)
    if (!n) return
    e.preventDefault() // no synthetic mouse events after the tap
    // A second tap near the first, soon after, is a DOUBLE-click (Avery:
    // "I can't double click on the windows").
    const now = Date.now()
    const prev = lastTap.current
    const c = prev && now - prev.at < DOUBLE_TAP_MS && Math.hypot(s.x - prev.x, s.y - prev.y) < DOUBLE_TAP_PX ? 2 : 1
    lastTap.current = c === 2 ? null : { at: now, x: s.x, y: s.y }
    // On a remote desktop (AVD / Windows App web client) every tap lands on a
    // canvas that always reports a focused field, so raising the keyboard on
    // tap popped it on EVERY click. There the keyboard is the toolbar button.
    if (!remoteDesktop) kbRef.current?.focus({ preventScroll: true })
    sendInput({ t: 'm', a: 'move', ...n })
    sendInput({ t: 'm', a: 'down', ...n, c })
    // A TAP (never a desktop click) says how much of the frame will still
    // show once the keyboard is up, so the server lifts a focused field
    // straight away (the keyboard covered the box again).
    const vis = remoteDesktop ? undefined : tapVisibleFraction()
    sendInput(vis === undefined ? { t: 'm', a: 'up', ...n, c } : { t: 'm', a: 'up', ...n, c, vis })
  }
  const tapVisibleFraction = (): number | undefined => {
    const img = imgRef.current
    if (!img) return undefined
    const r = img.getBoundingClientRect()
    if (!r.height) return undefined
    const wrap = wrapRef.current
    const wb = wrap ? wrap.getBoundingClientRect().bottom : Infinity
    return visibleFraction({ top: r.top, height: r.height }, Math.min(predictedVisibleBottom(), wb || Infinity))
  }

  // Typing: a visually hidden input takes focus on tap/click (it also raises
  // the phone keyboard); text goes as insertText, special keys as key events.
  const SPECIAL = new Set([
    'Enter', 'Backspace', 'Tab', 'Escape', 'Delete',
    'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End',
  ])
  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (SPECIAL.has(e.key)) {
      e.preventDefault()
      sendInput({ t: 'key', k: e.key })
    }
  }
  const onInput = (e: React.FormEvent<HTMLInputElement>) => {
    const v = e.currentTarget.value
    if (v) sendInput({ t: 'txt', v })
    e.currentTarget.value = ''
  }

  const go = (e: React.FormEvent) => {
    e.preventDefault()
    if (activeVm) {
      vmCtl.current?.open(vmAddr)
      setVmAddr('')
      return
    }
    const v = addr.trim()
    if (!v) return
    setEditing(false)
    send({ t: 'goto', url: v })
  }

  const host = (() => {
    try {
      return new URL(cur).hostname
    } catch {
      return cur
    }
  })()

  const remoteDesktop = isRemoteDesktopHost(host)

  const iconBtn =
    'shrink-0 rounded-pill p-1.5 text-ink-soft hover:bg-bubble hover:text-ink disabled:opacity-40 ' +
    'focus:outline-none focus-visible:ring-2 focus-visible:ring-blue'

  return (
    <section
      ref={sectionRef}
      aria-label={`Browser: ${host}`}
      data-pane-typing={typing ? '1' : undefined}
      className={clsx('flex min-h-0 flex-col', (typing || expanded) && 'flex-1')}
    >
      {/* Typing (keyboard up): every chrome row comes off so the page keeps
          the height the keyboard left — ONE compact bar (pane-kb-bar) stays
          (the page had shrunk to a ~70px strip). */}
      <div className={clsx('flex items-center gap-0.5 pb-1.5', typing && 'hidden')}>
        {/* On the VM tab the same buttons act on the VM's Chromium. */}
        <button
          type="button"
          aria-label="Back"
          disabled={!activeVm && !nav.back}
          onClick={() => (activeVm ? vmCtl.current?.key('ArrowLeft', ['alt']) : send({ t: 'back' }))}
          className={iconBtn}
        >
          <ArrowLeft size={14} />
        </button>
        <button
          type="button"
          aria-label="Forward"
          disabled={!activeVm && !nav.fwd}
          onClick={() => (activeVm ? vmCtl.current?.key('ArrowRight', ['alt']) : send({ t: 'forward' }))}
          className={iconBtn}
        >
          <ArrowRight size={14} />
        </button>
        <button
          type="button"
          aria-label="Reload"
          onClick={() =>
            activeVm
              ? vmCtl.current?.key('F5')
              : status.kind === 'live'
                ? send({ t: 'reload' })
                : setAttempt(a => a + 1)
          }
          className={iconBtn}
        >
          <ArrowClockwise size={14} />
        </button>
        {!activeVm && (<>
        <button
          type="button"
          aria-label="Zoom out"
          title="Zoom out (or pinch)"
          disabled={zoom.s <= ZOOM_MIN}
          onClick={() => zoomBy(1 / ZOOM_STEP)}
          className={iconBtn}
        >
          <MagnifyingGlassMinus size={14} />
        </button>
        <button
          type="button"
          aria-label="Zoom in"
          title="Zoom in (or pinch)"
          disabled={!frame || zoom.s >= ZOOM_MAX}
          onClick={() => zoomBy(ZOOM_STEP)}
          className={iconBtn}
        >
          <MagnifyingGlassPlus size={14} />
        </button>
        {zoom.s > ZOOM_MIN && (
          <button
            type="button"
            aria-label="Fit"
            title="Back to fit (or double tap with two fingers)"
            onClick={zoomFit}
            className="shrink-0 rounded-pill px-1.5 py-1 text-2xs font-medium tabular-nums text-blue hover:bg-bubble focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
          >
            {Math.round(zoom.s * 100)}%
          </button>
        )}
        </>)}
        {(remoteDesktop || activeVm) && (
          <button
            type="button"
            aria-label="Keyboard"
            data-testid="pane-keyboard"
            title={activeVm ? 'Type into the home VM' : 'Show the keyboard'}
            onPointerDown={keepFocus}
            onMouseDown={keepFocus}
            onClick={() => (activeVm ? vmCtl.current?.focusKeyboard() : kbRef.current?.focus({ preventScroll: true }))}
            className={iconBtn}
          >
            <Keyboard size={14} />
          </button>
        )}
        {activeVm && (
          <>
            <button
              type="button"
              aria-label="Paste to VM"
              data-testid="pane-vm-paste"
              title="Paste this device's clipboard into the VM (Shift-click: only set the VM's clipboard)"
              onPointerDown={keepFocus}
              onMouseDown={keepFocus}
              onClick={e => pasteNow(e.shiftKey)}
              className={iconBtn}
            >
              <ClipboardText size={14} />
            </button>
            <button
              type="button"
              aria-label="Copy from VM"
              data-testid="pane-vm-copy"
              title="Copy the VM's selection to this device"
              onPointerDown={keepFocus}
              onMouseDown={keepFocus}
              onClick={copyFromVm}
              className={iconBtn}
            >
              <Copy size={14} />
            </button>
          </>
        )}
        <form onSubmit={go} className="min-w-0 flex-1">
          <input
            aria-label={activeVm ? "Open a URL in the home VM" : 'Address'}
            placeholder={activeVm ? "Open a URL in the VM's Chromium" : undefined}
            value={activeVm ? vmAddr : addr}
            onChange={e => (activeVm ? setVmAddr(e.target.value) : setAddr(e.target.value))}
            onFocus={e => {
              if (activeVm) return
              setEditing(true)
              e.currentTarget.select()
            }}
            onBlur={() => setEditing(false)}
            inputMode="url"
            autoCapitalize="off"
            autoCorrect="off"
            spellCheck={false}
            className="w-full rounded-pill border border-line bg-paper px-2.5 py-1 text-2xs text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
          />
        </form>
        {!activeVm && (
        <button
          type="button"
          aria-label="Sign in from vault"
          aria-pressed={vaultOpen}
          title="Sign in from vault"
          onClick={() => {
            setCodeChoices(null)
            setVaultOpen(v => !v)
          }}
          className={iconBtn}
        >
          <Key size={14} />
        </button>
        )}
        {!activeVm && /^https?:\/\//i.test(cur) && (
          /* Out of Neo entirely: the page in this
             device's OWN browser (Safari on iOS), signed in as you there —
             not Pop out, which is the same Neo-driven browser in a window. */
          <button
            type="button"
            aria-label="Open in your browser"
            title="Open this page in your own browser, outside Neo"
            onClick={() => openExternal(curRef.current)}
            className={iconBtn}
          >
            <Compass size={14} />
          </button>
        )}
        {onToggleExpand && (
          <button
            type="button"
            aria-label={expanded ? 'Exit full screen' : 'Full screen'}
            aria-pressed={expanded}
            data-testid="pane-fullscreen"
            title={expanded ? 'Exit full screen (Esc)' : 'Full screen'}
            onClick={onToggleExpand}
            className={iconBtn}
          >
            {expanded ? <ArrowsIn size={14} /> : <ArrowsOut size={14} />}
          </button>
        )}
        {standalone
          ? onDock && (
              <button
                type="button"
                aria-label="Dock to side"
                title="Dock to the side of the thread (same browser)"
                onClick={() => onDock(curRef.current)}
                className={iconBtn}
              >
                <ArrowSquareIn size={14} />
              </button>
            )
          : onPopOut && (
              <button
                type="button"
                aria-label="Pop out"
                title="Pop out into its own window (same browser)"
                onClick={() => onPopOut(curRef.current)}
                className={iconBtn}
              >
                <ArrowSquareOut size={14} />
              </button>
            )}
        <button type="button" aria-label="Close the browser" title="Close" onClick={closePane} className={iconBtn}>
          <X size={14} />
        </button>
      </div>

      <RemoteControlBar
        className={clsx('pb-1.5', typing && 'hidden')}
        compact={narrow}
        runtime={resolveRuntime(runtime, devices, devicesLoaded)}
        onRuntime={setRuntime}
        devices={devices}
        loaded={devicesLoaded}
        runningOn={
          where.where === 'device'
            ? where.device || 'your computer'
            : where.where === 'server'
              ? 'Neo cloud (server)'
              : undefined
        }
        autoResolved={runtime === 'auto' && where.where ? (where.where === 'server' ? 'Neo cloud' : where.device) : ''}
        driver={control}
        onDriver={setDriver}
        driverAsk={driverAsk}
        verb="Reload"
        noun="this browser"
      />
      {stall && !vmTab && (
        <div
          role="alert"
          data-testid="pane-stall"
          className="mb-1.5 flex items-center gap-1.5 rounded-card border border-red-300 bg-red-50 px-2.5 py-1 text-2xs text-red-900"
        >
          <span className="min-w-0 flex-1">{stall.msg}</span>
          {stall.alt && stall.alt.label !== runtime && (
            <button
              type="button"
              onClick={() => {
                setStall(null)
                setRuntime(stall.alt!.label)
              }}
              className="shrink-0 rounded-pill border border-red-300 bg-white px-2 py-0.5 font-medium hover:bg-red-100"
            >
              Switch to {stallHost(stall.alt.label)}
            </button>
          )}
        </div>
      )}
      {gone && !vmTab && (
        <div
          role="status"
          data-testid="pane-tab-gone"
          className="mb-1.5 flex items-center gap-1.5 rounded-card border border-amber-300 bg-amber-50 px-2.5 py-1 text-2xs text-amber-900"
        >
          <span className="min-w-0 flex-1 truncate">{gone.msg}</span>
          {web && gone.url && (
            <button
              type="button"
              onClick={() => {
                dismissGone(task, gone)
                setGone(null)
                reopenUrl.current = gone.url
                setAttempt(a => a + 1)
              }}
              className="shrink-0 rounded-pill border border-amber-300 bg-white px-2 py-0.5 font-medium hover:bg-amber-100"
            >
              Reopen
            </button>
          )}
          <button
            type="button"
            aria-label="Dismiss"
            onClick={() => {
              dismissGone(task, gone)
              setGone(null)
            }}
            className="shrink-0 rounded-pill p-0.5 hover:bg-amber-100"
          >
            <X size={12} />
          </button>
        </div>
      )}
      {notice && (
        <div
          role="status"
          data-testid="pane-notice"
          className="mb-1.5 flex items-center gap-1.5 rounded-card border border-amber-300 bg-amber-50 px-2.5 py-1 text-2xs text-amber-900"
        >
          <span className="min-w-0 flex-1">{notice}</span>
          <button type="button" aria-label="Dismiss" onClick={() => setNotice('')} className="shrink-0 rounded-pill p-0.5 hover:bg-amber-100">
            <X size={12} />
          </button>
        </div>
      )}
      {payment?.has && !typing && control === 'you' && (
        <div data-testid="card-offer" className="mb-1.5 rounded-card border border-line bg-paper px-2.5 py-1 text-2xs">
          <div className="flex items-center gap-1.5">
            <CreditCard size={12} className="shrink-0 text-ink-soft" />
            <span className="min-w-0 flex-1 text-ink">
              {payment.fields.includes('number')
                ? 'This page asks for a card.'
                : `The card box here is from ${payment.unreachable.join(', ') || 'a payment provider'}, in a separate secure frame Neo can't reach. Type the card there yourself.`}
            </span>
            {payment.fields.includes('number') && (
              <button
                type="button"
                aria-expanded={cardOpen}
                onClick={() => {
                  setCardNote('')
                  setCardOpen(o => !o)
                }}
                className="shrink-0 rounded-pill bg-blue px-2 py-0.5 font-medium text-on-blue hover:opacity-90"
              >
                Fill card
              </button>
            )}
          </div>
          {cardOpen && (
            <ul className="mt-1 space-y-0.5" aria-label="Cards in your vault">
              {cardEntries(entries).length === 0 ? (
                <li className="text-ink-muted">{vaultErr || (entries ? 'No cards in your vault.' : 'Loading your vault…')}</li>
              ) : (
                cardEntries(entries).map(e => (
                  <li key={e.id}>
                    <button
                      type="button"
                      onClick={() => {
                        setCardOpen(false)
                        setCardNote('Filling the card…')
                        send({ t: 'vault_card_fill', entry_id: e.id })
                      }}
                      className="w-full truncate rounded-pill px-2 py-0.5 text-left hover:bg-bubble"
                    >
                      {e.label || e.brand || 'Card'}
                      {e.last4 ? ` ending ${e.last4}` : ''}
                    </button>
                  </li>
                ))
              )}
            </ul>
          )}
          {cardNote && <p data-testid="card-note" className="mt-0.5 text-ink-soft">{cardNote}</p>}
        </div>
      )}
      {!web && !typing && (
        <div className="mb-1.5 flex flex-col items-start gap-0.5">
          <button
            type="button"
            data-testid="pane-save-signin"
            disabled={save.stage === 'pending'}
            onClick={saveSignIn}
            className="self-start rounded-pill bg-blue px-3 py-1 text-2xs font-medium text-on-blue hover:brightness-110 disabled:opacity-60"
          >
            {save.stage === 'pending' ? 'Checking…' : "I'm signed in"}
          </button>
          {save.msg && (
            <p
              data-testid="pane-save-note"
              data-stage={save.stage}
              role={save.stage === 'error' ? 'alert' : 'status'}
              className={`text-2xs ${save.stage === 'error' ? 'text-orange-deep' : save.stage === 'ok' ? 'text-ink' : 'text-ink-soft'}`}
            >
              {save.msg}
            </p>
          )}
        </div>
      )}
      {showBar && best && !typing && (
        <div
          data-testid="signin-bar"
          className="mb-1.5 flex items-center gap-1.5 rounded-pill border border-line bg-paper py-0.5 pl-2.5 pr-0.5 text-2xs"
        >
          <Key size={12} className="shrink-0 text-ink-soft" />
          <button type="button" onClick={() => signIn(best)} className="min-w-0 flex-1 truncate text-left font-medium text-blue hover:underline">
            Sign in as {best.username}
          </button>
          <button
            type="button"
            onClick={() => {
              setCodeChoices(null)
              setVaultOpen(true)
            }}
            className="shrink-0 rounded-pill px-2 py-0.5 text-ink-soft hover:bg-bubble"
          >
            other
          </button>
        </div>
      )}
      {offerSite && !typing && (
        <div
          role="group"
          aria-label="Remember this site"
          data-testid="add-site-prompt"
          className="mb-1.5 flex flex-wrap items-center gap-1.5 rounded-card border border-line bg-paper px-2.5 py-1 text-2xs"
        >
          <span className="min-w-0 flex-1 text-ink">
            Use <b>{offerSite.entry.label || offerSite.entry.username}</b> on <b>{offerSite.host}</b> from now on?
          </span>
          <button
            type="button"
            onClick={() => void addSite()}
            className="shrink-0 rounded-pill bg-blue px-2 py-0.5 font-medium text-on-blue hover:opacity-90"
          >
            Add site
          </button>
          <button
            type="button"
            onClick={() => setOfferSite(null)}
            className="shrink-0 rounded-pill border border-line px-2 py-0.5 hover:bg-bubble"
          >
            Just this time
          </button>
        </div>
      )}
      {!typing && (
        <PaneSavePrompt
          offer={credOffer}
          saved={credSaved}
          onReply={(id, choice) => {
            send({ t: 'cred_reply', id, choice })
            setCredDetail(false)
            if (choice === 'dismiss') {
              credShown.current = null
              setCredOffer(null)
            }
          }}
          onUndo={id => send({ t: 'cred_undo', id })}
          onDone={() => setCredSaved(null)}
          onDetails={() => setCredDetail(d => !d)}
          detailsOpen={credDetail}
        />
      )}
      {!typing && credOffer && credDetail && credOffer.action !== 'totp' && (() => {
        const o = credOffer
        const match = o.entry_id ? (entries || []).find(e => String(e.id) === String(o.entry_id)) || null : null
        return (
          <VaultEntryDetail
            key={o.id}
            mode={o.action === 'update' || match ? 'update' : 'new'}
            entry={match}
            proposed={{
              label: match ? undefined : o.host,
              username: o.username,
              host: o.host,
              hasPassword: true,
              hasTotp: !!o.with_totp,
            }}
            loadStored={match ? () => revealVaultEntry(String(match.id)).then(r => r.entry) : undefined}
            loadProposed={() => new Promise<Proposed>((resolve, reject) => {
              peekWait.current?.reject(new Error('superseded'))
              peekWait.current = { id: o.id, resolve, reject }
              send({ t: 'cred_peek', id: o.id })
              window.setTimeout(() => {
                if (peekWait.current?.id === o.id && peekWait.current.resolve === resolve) {
                  peekWait.current = null
                  reject(new Error('No answer from the browser session. Try again.'))
                }
              }, 10000)
            })}
            onCommit={edits => {
              send({ t: 'cred_reply', id: o.id, choice: 'save', edits })
              setCredDetail(false)
            }}
            onClose={() => setCredDetail(false)}
          />
        )
      })()}
      {vaultOpen && !typing && (
        <AddAuthenticator host={host} onAdd={value => send({ t: 'cred_totp_add', value })} />
      )}
      {vaultOpen && !typing && (
        <PaneVault
          cur={cur}
          entries={entries}
          err={vaultErr}
          lastId={lastId}
          note={vaultNote}
          codeChoices={codeChoices}
          onSignIn={signIn}
          onFill={fillOnly}
          onCode={e => void sendCode(e)}
          onClose={() => {
            setVaultOpen(false)
            if (otpPending.current) void sendCode(null)
          }}
        />
      )}
      {fileAsk && (
        <div
          data-testid="pane-file-bar"
          role="status"
          className="mb-1.5 flex flex-wrap items-center gap-2 rounded-card border border-blue bg-paper px-3 py-1.5 text-2xs text-ink"
        >
          <span className="flex-1">
            {fileAsk.note || `This page wants ${fileAsk.multiple ? 'files' : 'a file'} from you.`}
          </span>
          <input
            ref={fileInputRef}
            type="file"
            data-testid="pane-file-input"
            className="hidden"
            multiple={fileAsk.multiple}
            onChange={e => {
              const list = Array.from(e.currentTarget.files || [])
              e.currentTarget.value = ''
              if (list.length) void sendFiles(list)
            }}
          />
          <button
            type="button"
            data-testid="pane-file-choose"
            disabled={fileAsk.busy}
            onClick={() => fileInputRef.current?.click()}
            className="rounded-pill bg-blue px-3 py-1 font-medium text-on-blue hover:brightness-110 disabled:opacity-60"
          >
            {fileAsk.busy ? 'Uploading…' : fileAsk.multiple ? 'Choose files' : 'Choose file'}
          </button>
          <button
            type="button"
            aria-label="Cancel upload"
            data-testid="pane-file-cancel"
            onClick={() => {
              setFileAsk(null)
              send({ t: 'files_cancel' })
            }}
            className="rounded-pill px-2 py-1 text-ink-muted hover:bg-bubble"
          >
            ✕
          </button>
        </div>
      )}
      {copyOffer && (
        <div
          data-testid="pane-copy-bar"
          role="status"
          className="mb-1.5 flex items-center gap-2 rounded-card border border-blue bg-paper px-3 py-1.5 text-2xs text-ink"
        >
          {copyOffer.done ? (
            <span className="flex-1 font-medium">Copied to this device. Paste it anywhere.</span>
          ) : (
            <>
              <span className="flex-1">
                Copied in {copyOffer.vm ? 'the VM' : 'the browser'} ({copyOffer.what})
              </span>
              <button
                type="button"
                data-testid="pane-copy-to-device"
                onPointerDown={keepFocus}
                onMouseDown={keepFocus}
                onClick={copyToDevice}
                className="rounded-pill bg-blue px-3 py-1 font-medium text-on-blue hover:brightness-110"
              >
                Copy to this device
              </button>
              <button
                type="button"
                aria-label="Dismiss"
                onClick={dismissCopy}
                className="rounded-pill px-2 py-1 text-ink-muted hover:bg-bubble"
              >
                ✕
              </button>
            </>
          )}
        </div>
      )}
      {(typing || pasteField) && (
        <div data-testid="pane-kb-bar" className="mb-1.5 flex flex-wrap items-center gap-1.5 text-2xs">
          {control === 'neo' && !activeVm && (
            <button
              type="button"
              data-testid="pane-kb-takeover"
              onPointerDown={keepFocus}
              onMouseDown={keepFocus}
              onClick={() => setDriver('you')}
              className="rounded-pill border border-blue bg-paper px-3 py-1 font-medium text-blue hover:bg-bubble"
            >
              Take over
            </button>
          )}
          <button
            type="button"
            onPointerDown={keepFocus}
            onMouseDown={keepFocus}
            onClick={nextField}
            disabled={control === 'neo' && !activeVm}
            className="rounded-pill border border-line bg-paper px-3 py-1 font-medium text-ink hover:bg-bubble disabled:opacity-40"
          >
            Next field
          </button>
          <button
            type="button"
            onPointerDown={keepFocus}
            onMouseDown={keepFocus}
            onClick={() => pasteNow()}
            disabled={control === 'neo' && !activeVm}
            className="rounded-pill border border-line bg-paper px-3 py-1 font-medium text-ink hover:bg-bubble disabled:opacity-40"
          >
            Paste
          </button>
          {activeVm && (
            <button
              type="button"
              data-testid="pane-vm-set-clip"
              onPointerDown={keepFocus}
              onMouseDown={keepFocus}
              onClick={() => pasteNow(true)}
              className="rounded-pill border border-line bg-paper px-3 py-1 font-medium text-ink hover:bg-bubble"
            >
              Set VM clipboard
            </button>
          )}
          <span className="flex-1" />
          <button
            type="button"
            onPointerDown={keepFocus}
            onMouseDown={keepFocus}
            onClick={doneTyping}
            className="rounded-pill bg-blue px-3 py-1 font-medium text-on-blue hover:brightness-110"
          >
            Done typing
          </button>
          {pasteField && (
            // VISIBLE and in view: iOS offers Paste only on a long-press of an
            // on-screen editable. 16px text so iOS doesn't zoom the page.
            // data-pane-kb keeps the pane in typing mode while it has focus.
            <input
              ref={pasteRef}
              data-pane-kb
              data-testid="pane-paste-field"
              aria-label={activeVm ? 'Paste into the home VM' : 'Paste into the page'}
              placeholder={PASTE_HINT}
              onPaste={onPaste}
              onKeyDown={activeVm ? undefined : onKeyDown}
              onInput={
                activeVm
                  ? e => {
                      // typed into the fallback field: it goes as one paste
                      const v = e.currentTarget.value
                      e.currentTarget.value = ''
                      if (v) sendPaste(v)
                    }
                  : onInput
              }
              autoCapitalize="off"
              autoCorrect="off"
              autoComplete="off"
              spellCheck={false}
              className="w-full basis-full rounded-card border border-blue bg-paper px-3 py-2 text-ink placeholder:text-ink-muted"
              style={{ fontSize: 16 }}
            />
          )}
        </div>
      )}
      {(showStrip(tabs) || homeVms.length > 0 || (web && elsewhereCount(surfaces) > 0)) && !typing && (
        <div className="flex items-start gap-1 pb-1.5">
        {web && elsewhereCount(surfaces) > 0 && (
          <AllBrowsersMenu
            surfaces={surfaces}
            current={
              activeVm
                ? `vm:${activeVm.device_id}`
                : `tab:${(tabs.find(t => t.shown) ?? tabs.find(t => t.active))?.id ?? ''}`
            }
            onPick={s => void pickSurface(s)}
          />
        )}
        <div role="tablist" aria-label="This thread's tabs" data-testid="pane-tabs" className="flex min-w-0 flex-1 gap-1 overflow-x-auto">
          {tabs.map(t => (
            <div
              key={t.id}
              className={clsx(
                'flex min-w-0 max-w-[11rem] shrink-0 items-center rounded-pill border text-2xs',
                !vmTab && (t.shown || (t.active && !tabs.some(x => x.shown)))
                  ? 'border-blue bg-bubble text-ink'
                  : 'border-transparent text-ink-soft hover:bg-bubble',
              )}
            >
              <button
                type="button"
                role="tab"
                aria-selected={!vmTab && (t.shown || t.active)}
                title={t.url}
                onClick={() => {
                  if (vmTab) setVmTab(null)
                  if (t.shown) return
                  forgetFrame(task, platform)
                  send({ t: 'switch_tab', id: t.id })
                }}
                className="min-w-0 truncate px-2 py-1 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
              >
                {tabLabel(t)}
              </button>
              <button
                type="button"
                aria-label={`Close ${tabLabel(t)}`}
                onClick={() => send({ t: 'close_tab', id: t.id })}
                className="shrink-0 rounded-pill px-1 py-1 text-ink-muted hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
              >
                ×
              </button>
            </div>
          ))}
          {homeVms.length > 0 && !tabs.length && (
            // The page itself, so there is a way back from the VM tab.
            <button
              type="button"
              role="tab"
              aria-selected={!vmTab}
              onClick={() => setVmTab(null)}
              className={clsx(
                'min-w-0 max-w-[11rem] shrink-0 truncate rounded-pill border px-2 py-1 text-2xs focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
                !vmTab ? 'border-blue bg-bubble text-ink' : 'border-transparent text-ink-soft hover:bg-bubble',
              )}
            >
              {host}
            </button>
          )}
          {homeVms.map(v => (
            <button
              key={`vm:${v.device_id}`}
              type="button"
              role="tab"
              data-testid="pane-tab-home-vm"
              aria-selected={vmTab === v.device_id}
              title={`Your home VM on ${v.label}`}
              onClick={() => setVmTab(v.device_id)}
              className={clsx(
                'min-w-0 max-w-[11rem] shrink-0 truncate rounded-pill border px-2 py-1 text-2xs focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
                vmTab === v.device_id ? 'border-blue bg-bubble text-ink' : 'border-transparent text-ink-soft hover:bg-bubble',
              )}
            >
              {vmTabLabel(v, homeVms.length > 1)}
            </button>
          ))}
        </div>
        </div>
      )}
      {activeVm ? (
        <HomeVmView
          key={activeVm.device_id}
          vm={activeVm}
          expanded={expanded}
          ctlRef={vmCtl}
          onCopyFallback={text => offerCopy(text, true)}
        />
      ) : (
      <>
      <div
        ref={wrapRef}
        data-no-dock-swipe
        data-testid="pane-frame"
        className={clsx(
          'pin-card-solid relative rounded-card border border-line bg-paper',
          typing
            ? 'min-h-0 flex-1 overflow-y-auto overscroll-contain'
            : expanded
              ? 'flex min-h-0 flex-1 items-center justify-center overflow-hidden'
              : 'overflow-hidden',
        )}
      >
        {frame ? (
          <img
            ref={imgRef}
            src={frame}
            alt={`Live browser showing ${host}`}
            draggable={false}
            onMouseDown={onMouseDown}
            onMouseUp={onMouseUp}
            onMouseMove={onMouseMove}
            onWheel={onWheel}
            onTouchStart={onTouchStart}
            onTouchMove={onTouchMove}
            onTouchEnd={onTouchEnd}
            onContextMenu={e => e.preventDefault()}
            onLoad={e => {
              const i = e.currentTarget
              if (i.naturalWidth && i.naturalHeight) setAspect(i.naturalWidth / i.naturalHeight)
            }}
            style={{
              ...(zoom.s > 1 ? { transform: zoomTransform(zoom), transformOrigin: '0 0' } : {}),
              ...(expanded && !typing && fitBox && aspect > 0
                ? (() => {
                    const w = Math.min(fitBox.w, fitBox.h * aspect)
                    return { width: Math.floor(w), height: Math.floor(w / aspect) }
                  })()
                : {}),
            }}
            className={clsx(
              'block touch-none select-none',
              !(expanded && !typing && fitBox && aspect > 0) && 'w-full',
              control === 'neo' ? 'cursor-not-allowed' : 'cursor-pointer',
            )}
          />
        ) : (
          <div className="flex aspect-[4/5] items-center justify-center gap-2 text-2xs text-ink-muted">
            <Globe size={16} className="animate-pulse" />
            {status.kind === 'error'
              ? 'Browser stopped'
              : stall
                ? 'No picture: this device isn’t drawing (see above).'
                : `Opening ${host}…`}
          </div>
        )}
        {/* The ONE input the keyboard types into. In view (top-left of the
            frame, never -9999px) and 16px: iOS scrolls the page to bring an
            off-screen focus into view and zooms on text under 16px, and both
            made the keyboard jump closed and open again. */}
        <input
          ref={kbRef}
          data-pane-kb
          aria-label="Type into the page"
          onKeyDown={onKeyDown}
          onInput={onInput}
          onPaste={onPaste}
          autoCapitalize="off"
          autoCorrect="off"
          autoComplete="off"
          spellCheck={false}
          tabIndex={-1}
          className="pointer-events-none absolute left-0 top-0 h-px w-px border-0 bg-transparent p-0 text-transparent caret-transparent opacity-0"
          style={{ fontSize: 16 }}
        />
      </div>

      <p
        className={clsx(
          'pt-1.5 text-2xs',
          typing && 'hidden',
          status.kind === 'error' || (signin && !signin.ok) ? 'text-amber-700' : 'text-ink-muted',
        )}
        aria-live="polite"
      >
        {signin && status.kind === 'live' ? (
          signin.msg || STAGE_TEXT[signin.stage] || 'Signing in…'
        ) : status.kind === 'error' ? (
          <>
            {status.msg}{' '}
            {status.retry && (
              <button
                type="button"
                className="underline"
                onClick={() => {
                  if (movedAway.current) takeoverNext.current = true
                  setAttempt(a => a + 1)
                }}
              >
                {movedAway.current ? 'Bring it back here' : 'Retry'}
              </button>
            )}
          </>
        ) : status.kind === 'closed' ? (
          <>
            The browser session ended.{' '}
            <button type="button" className="underline" onClick={() => setAttempt(a => a + 1)}>
              Reopen
            </button>
          </>
        ) : control === 'neo' ? (
          `Neo is driving${neoDoing ? ` (${neoDoing})` : ''}. Tap Take over to drive.`
        ) : where.where === 'device' ? (
          `Live in your Chrome${where.device ? ` on ${where.device}` : ''}. Ask in the thread and Neo can drive it with you.`
        ) : where.where === 'server' ? (
          'Live on Neo’s cloud browser. Ask in the thread and Neo can drive it with you.'
        ) : (
          'Connecting…'
        )}
      </p>
      </>
      )}
    </section>
  )
}
