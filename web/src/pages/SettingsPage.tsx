import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  At,
  CheckCircle,
  Alarm as AlarmIcon,
  WarningOctagon,
  Bell,
  EnvelopeSimple,
  SlackLogo,
  MicrosoftTeamsLogo,
  DeviceMobile,
  Link as LinkIcon,
  HandWaving,
  CaretDown,
  CaretRight,
} from '@phosphor-icons/react'
import { PhoneSettings } from '../components/PhoneSettings'
import { ViewportReadout } from '../components/ViewportReadout'
import { HandsFreeSettings } from '../components/HandsFreeSettings'
import { ReminderSettings } from '../components/ReminderSettings'
import { PhoneNumbersSettings } from '../components/PhoneNumbersSettings'
import { TextMessagingSettings } from '../components/TextMessagingSettings'
import { EmailFootersSettings } from '../components/EmailFootersSettings'
import { SetupChecklistPane } from '../components/SetupChecklist'
import { deviceRunning, type DeviceSetup } from '../lib/setupChecklist'
import { DesktopAppPane, DeviceDownloads, NoDevicesYet } from '../components/DesktopApp'
import { DevicePermissions } from '../components/DevicePermissions'
import { DeviceShares } from '../components/DeviceShares'
import type { SettingsPane } from './settings/panes'
import clsx from 'clsx'
import { AccentButton } from '../components/ui'
import { TOUR_REPLAY_EVENT } from '../components/OnboardingTour'
import {
  getSettings, updateSettings, getIntegrations, getMe, listOrgApps, isAdminRole,
  getNotificationChannels,
} from '../lib/api'
import type { ModelOption } from '../lib/api'
import { foldDefaultRow } from '../lib/modelRows'
import { HOMEPAGE_TABS, cacheHomepage } from '../lib/homepage'
import { cacheShowThreadCost } from '../lib/money'
import { cacheRainbowRoad } from '../lib/rainbowRoad'
import { ThemeToggle } from '../components/ThemeToggle'
import { AiCompaniesSettings } from '../components/AiPermission'
import { DeleteAccount } from '../components/DeleteAccount'

/**
 * Per-user settings. v1: the priority order of chat channels Neo uses to
 * confirm an email draft before replying-all on a thread. Toggle a channel on/
 * off; enabled ones are used in the fixed priority order (web → slack → teams),
 * and email is the always-on fallback when none of your chat channels apply.
 */
const CHANNELS: { key: string; label: string; desc: string }[] = [
  { key: 'web', label: 'Web', desc: 'Confirm right here in the Neo app' },
  { key: 'slack', label: 'Slack', desc: 'DM from Neo' },
  { key: 'teams', label: 'Teams', desc: 'Chat from Neo in Teams' },
]

/** Slug → display name for the contacts-source toggles. Slugs not listed fall
 *  back to the raw slug. */
const CONTACTS_APP_LABELS: Record<string, string> = {
  ms_graph: 'Outlook / Microsoft 365',
  slack: 'Slack',
  hubspot: 'HubSpot',
  google_primary: 'Google',
}

/** The bell. Keep this vocabulary in lockstep with the server's
 *  _NOTIFY_CHANNEL_KEYS / _NOTIFY_EVENT_KEYS (neo/core/storage.py) — those
 *  are the only keys a PATCH is allowed to set. "inapp" has no toggle (it's
 *  always on, same as the D11 mock); teams/imessage aren't real toggles
 *  either — GET /api/notifications/channels reports them unreachable today,
 *  so they always render as a "Connect" link rather than a switch. */
type NotifyChannelRow = { key: string; label: string; desc: string; Icon: typeof EnvelopeSimple }
const NOTIFY_CHANNEL_ROWS: NotifyChannelRow[] = [
  { key: 'inapp', label: 'In-app', desc: 'The bell, right here', Icon: Bell },
  { key: 'email', label: 'Email', desc: 'A copy to your connected mailbox', Icon: EnvelopeSimple },
  { key: 'slack', label: 'Slack', desc: 'DM from Neo', Icon: SlackLogo },
  { key: 'teams', label: 'Microsoft Teams', desc: 'Not connected yet', Icon: MicrosoftTeamsLogo },
  { key: 'imessage', label: 'iMessage', desc: 'Pair a Mac to enable', Icon: DeviceMobile },
]

type NotifyEventRow = { key: string; label: string; desc: string; Icon: typeof At }
const NOTIFY_EVENT_ROWS: NotifyEventRow[] = [
  { key: 'approval', label: 'A card needs my approval', desc: 'A draft, send, or self-mod change is waiting on you', Icon: CheckCircle },
  { key: 'reminder', label: 'A reminder I set fires', desc: "Reminders you asked for. Neo's own check-ins never ping you", Icon: AlarmIcon },
  { key: 'blocked', label: 'A thread is blocked on me', desc: 'Long-running work that needs your decision to continue', Icon: WarningOctagon },
  { key: 'mention', label: 'Someone @mentions me', desc: 'A teammate tags you on a task', Icon: At },
  { key: 'request', label: 'Someone needs my yes', desc: "Another person's Neo asks for your access, a share, or a decision", Icon: HandWaving },
]

/** Human words for a remote recovery command. */
function commandText(cmd?: string | null): string {
  return cmd === 'restart_browser'
    ? 'Restart browser'
    : cmd === 'reset_browser_profile'
      ? 'Reset browser'
      : cmd === 'relaunch_app'
        ? 'Relaunch app'
        : cmd || 'Command'
}

/** Human words for a browser self-heal ladder step. */
function recoveryStepText(step: string): string {
  return step === 'clear-locks'
    ? 'cleared stale locks'
    : step === 'drop-crash-state'
      ? 'cleared crash-prone browser state'
      : step === 'fresh-profile'
        ? 'started a fresh browser profile'
        : step
}

export function SettingsPage({ pane }: { pane: SettingsPane }) {
  const [enabled, setEnabled] = useState<string[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)

  // Contacts-apps toggle group. `contactsApps` = currently enabled sources;
  // `contactsCandidates` = the contacts-capable slugs that are also connected
  // (contacts_app_options ∩ connected integrations).
  const [contactsApps, setContactsApps] = useState<string[] | null>(null)
  const [contactsCandidates, setContactsCandidates] = useState<string[]>([])
  const [contactsSaving, setContactsSaving] = useState(false)
  const [contactsSaved, setContactsSaved] = useState(false)

  // Mirror-by-default toggles: auto-connect new threads to Slack/Teams so they
  // mirror there without connecting per-thread. `null` until loaded.
  const [mirror, setMirror] = useState<{ slack: boolean; teams: boolean } | null>(null)
  const [mirrorSaving, setMirrorSaving] = useState(false)
  const [mirrorSaved, setMirrorSaved] = useState(false)

  // New-thread defaults: what a thread you start is born with. The model and
  // the steering wheel are both per-thread controls; these are the values they
  // start at, so you don't set them again on every thread. `null` until loaded.
  const [newThread, setNewThread] =
    useState<{ model: string; selfDriving: boolean } | null>(null)
  const [modelOptions, setModelOptions] = useState<ModelOption[]>([])
  const [moreModels, setMoreModels] = useState(false)
  const modelRows = foldDefaultRow(modelOptions, newThread?.model ?? '')
  const [newThreadSaving, setNewThreadSaving] = useState(false)
  const [newThreadSaved, setNewThreadSaved] = useState(false)

  // Hands-free ("auto") self-driving — account-level gate, off by default.
  // Turning it ON opens the risk panel; only its "I understand" button saves
  // (with acknowledge_risks, which the server requires). `null` until loaded.
  const [fullAuto, setFullAuto] = useState<boolean | null>(null)
  const [fullAutoAckOpen, setFullAutoAckOpen] = useState(false)
  const [fullAutoSaving, setFullAutoSaving] = useState(false)
  const [canAutoShip, setCanAutoShip] = useState(false)
  const [autoShip, setAutoShip] = useState<boolean | null>(null)
  const [autoShipSaving, setAutoShipSaving] = useState(false)
  // Rainbow road: Full Autopilot's sub-setting, off by default.
  const [rainbowRoad, setRainbowRoad] = useState<boolean | null>(null)
  const [rainbowRoadSaving, setRainbowRoadSaving] = useState(false)

  // Start page: which surface the app opens on. "" = Home, "tab:<route>" for a
  // built-in tab, "app:<slug>" for one of your apps. Cached to localStorage so
  // the pre-router redirect can act on it synchronously (see lib/homepage.ts).
  const [homepage, setHomepage] = useState<string | null>(null)
  const [homepageSaving, setHomepageSaving] = useState(false)
  const [homepageSaved, setHomepageSaved] = useState(false)
  // Apps offerable as a start page: only the ones this viewer may see (the
  // server decides that — this list is whatever /api/org/apps returns) AND
  // that actually ship a page to open. An app with no UI would land you on
  // "this app has no page yet" every morning.
  const [startApps, setStartApps] = useState<{ value: string; label: string }[]>([])
  // Only true once the list has actually come back. Without it, a saved app
  // target reads as "not available to you anymore" for the split second before
  // its own row arrives.
  const [startAppsLoaded, setStartAppsLoaded] = useState(false)
  useEffect(() => {
    const ctrl = new AbortController()
    listOrgApps(ctrl.signal)
      .then(rows => {
        setStartApps(
          rows
            .filter(a => a._has_ui && !a._archived)
            .map(a => ({ value: `app:${a.slug}`, label: a.display_name || a.slug })),
        )
        setStartAppsLoaded(true)
      })
      .catch(() => {
        // The tab options still work; you just don't get app targets offered.
        if (!ctrl.signal.aborted) setStartAppsLoaded(true)
      })
    return () => ctrl.abort()
  }, [])
  const [isAdmin, setIsAdmin] = useState(false)
  useEffect(() => {
    const ctrl = new AbortController()
    getMe(ctrl.signal)
      .then(me => setIsAdmin(isAdminRole(me.role)))
      .catch(() => {})
    return () => ctrl.abort()
  }, [])

  // Keep echo@ on the Cc of emails Neo drafts for you. OFF by default
  // — this switch is how you get the old always-cc behavior back.
  const [ccEcho, setCcEcho] = useState<boolean | null>(null)
  // Auto meeting prep threads. ON by default; `null` until loaded.
  const [meetingPrep, setMeetingPrep] = useState<boolean | null>(null)
  const [meetingPrepSaving, setMeetingPrepSaving] = useState(false)
  const [meetingPrepSaved, setMeetingPrepSaved] = useState(false)
  const [ccSaving, setCcSaving] = useState(false)
  const [ccSaved, setCcSaved] = useState(false)

  // Show what a thread has cost, on its header and on every task-list row.
  // OFF by default: the number is always accumulated, this
  // only decides whether it's painted. `null` until loaded.
  const [showCost, setShowCost] = useState<boolean | null>(null)
  const [showCostSaving, setShowCostSaving] = useState(false)
  const [showCostSaved, setShowCostSaved] = useState(false)

  // Notification bell: which delivery channels are on, and which event kinds
  // notify at all. `null` until loaded; a key ABSENT from either dict reads
  // as true (see UserSettings.notify_channels/notify_events).
  const [notifyChannels, setNotifyChannels] = useState<Record<string, boolean> | null>(null)
  const [notifyChannelsSaving, setNotifyChannelsSaving] = useState(false)
  const [notifyChannelsSaved, setNotifyChannelsSaved] = useState(false)
  const [notifyEvents, setNotifyEvents] = useState<Record<string, boolean> | null>(null)
  const [notifyEventsSaving, setNotifyEventsSaving] = useState(false)
  const [notifyEventsSaved, setNotifyEventsSaved] = useState(false)
  // Live per-user reachability (GET /api/notifications/channels) — greys out
  // a channel toggle that wouldn't actually deliver anything. `null` until
  // loaded; teams/imessage always come back false today.
  const [notifyAvailable, setNotifyAvailable] = useState<Record<string, boolean> | null>(null)
  useEffect(() => {
    const ctrl = new AbortController()
    getNotificationChannels(ctrl.signal)
      .then(r => setNotifyAvailable(r.channels ?? {}))
      .catch(() => {
        if (!ctrl.signal.aborted) setNotifyAvailable({})
      })
    return () => ctrl.abort()
  }, [])

  // Paired Neo desktop clients (browser-bridge runtimes) with live heartbeat
  // state. Polled while the page is open so "online" is trustworthy.
  type DesktopDevice = {
    label: string
    user?: string | null
    paired_at?: string | null
    online?: boolean
    /** Heard from within the dispatch window but not the last few minutes:
     *  the app quit or the Mac is asleep. NOT running. */
    quiet?: boolean
    bridge_ready?: boolean
    bridge_running?: boolean | null
    bridge_error?: string | null
    /** The app advertised a browser tunnel without a gate token (pre-0.8.0):
     *  anyone holding its URL could drive that browser. */
    bridge_insecure?: boolean
    imessage?: {
      running?: boolean
      supported?: boolean
      lastError?: string | null
      lastSyncAt?: number | null
      /** Newest chat.db row, unix ms. */
      newestMessageAt?: number | null
      /** IDS sign-in hint; absent/null = unknown. */
      signedIn?: boolean | null
    } | null
    /** Server-computed: "Messages not signed in" / "No new texts on this Mac
     *  for N days" — a relay that says it is fine but receives nothing. */
    imessage_warning?: string | null
    seconds_ago?: number | null
    version?: string | null
    platform?: string | null
    arch?: string | null
    latest_version?: string | null
    update_available?: boolean
    update_hold?: string | null
    update_error?: string | null
    updating?: boolean
    update_requested_at?: string | null
    update_queued?: boolean
    /** The desktop app's own setup self-check (0.8.2+); null = older app. */
    setup?: DeviceSetup | null
    /** 0.8.8+: the browser self-heal ladder. null = healthy (or older app). */
    bridge_recovery?: {
      state?: 'recovering' | 'down'
      failures?: number
      step?: string | null
      steps?: string[]
      reason?: string | null
      retryInSecs?: number | null
    } | null
    /** This app understands Restart browser / Reset browser / Relaunch app. */
    commands_supported?: boolean
    command_pending?: { cmd?: string; at?: string | null; delivered?: boolean } | null
    command_result?: { cmd?: string; ok?: boolean; error?: string | null; at?: string | null } | null
  }
  const [devices, setDevices] = useState<DesktopDevice[] | null>(null)
  const [unpairing, setUnpairing] = useState<string | null>(null)
  // label -> 'sending' | 'queued' | 'failed'. The tap does not install
  // anything by itself: it leaves a command for the Mac's next heartbeat
  // (~30s), so the button says "Update queued" rather than pretending.
  const [updatingDevice, setUpdatingDevice] = useState<Record<string, string>>({})
  // label -> 'sending:<cmd>' | 'queued:<cmd>' | 'failed:<cmd>' for the
  // recovery buttons: like Update, a tap queues a command for
  // the device's next heartbeat.
  const [commandState, setCommandState] = useState<Record<string, string>>({})
  useEffect(() => {
    let stopped = false
    const load = async () => {
      try {
        const r = await fetch('/api/desktop/status')
        const d = (await r.json()) as { ok?: boolean; devices?: DesktopDevice[] }
        if (!stopped && d?.ok) setDevices(Array.isArray(d.devices) ? d.devices : [])
      } catch {
        /* keep last state */
      }
    }
    void load()
    const iv = window.setInterval(load, 30000)
    return () => {
      stopped = true
      window.clearInterval(iv)
    }
  }, [])

  const updateDevice = async (label: string) => {
    setUpdatingDevice(u => ({ ...u, [label]: 'sending' }))
    try {
      const r = await fetch(`/api/desktop/devices/${encodeURIComponent(label)}/update`, {
        method: 'POST',
      })
      const d = (await r.json().catch(() => ({}))) as { ok?: boolean }
      setUpdatingDevice(u => ({ ...u, [label]: d?.ok ? 'queued' : 'failed' }))
      // Pull the list again so update_queued comes from the server, not
      // just this tab's memory.
      if (d?.ok) {
        try {
          const s = await fetch('/api/desktop/status')
          const j = (await s.json()) as { ok?: boolean; devices?: DesktopDevice[] }
          if (j?.ok && Array.isArray(j.devices)) setDevices(j.devices)
        } catch {
          /* next poll corrects */
        }
      }
    } catch {
      setUpdatingDevice(u => ({ ...u, [label]: 'failed' }))
    }
  }

  const sendDeviceCommand = async (label: string, cmd: string) => {
    setCommandState(c => ({ ...c, [label]: `sending:${cmd}` }))
    try {
      const r = await fetch(`/api/desktop/devices/${encodeURIComponent(label)}/command`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ cmd }),
      })
      const d = (await r.json().catch(() => ({}))) as { ok?: boolean }
      setCommandState(c => ({ ...c, [label]: `${d?.ok ? 'queued' : 'failed'}:${cmd}` }))
    } catch {
      setCommandState(c => ({ ...c, [label]: `failed:${cmd}` }))
    }
  }

  const unpair = async (label: string) => {
    if (unpairing === label) {
      try {
        await fetch(`/api/desktop/devices/${encodeURIComponent(label)}`, { method: 'DELETE' })
        setDevices(ds => (ds ? ds.filter(d => d.label !== label) : ds))
      } catch {
        /* leave list; next poll corrects */
      } finally {
        setUnpairing(null)
      }
    } else {
      setUnpairing(label)
    }
  }

  // What KIND of machine this row is. The label is whatever the box calls
  // itself, and a hostname is not a device type: "OwnersMBP" is in fact a
  // Windows VM ("I dont even know what the 0.62 device is?
  // ... it should say the type of device").
  const deviceKind = (d: DesktopDevice) => {
    if (d.platform === 'win32') return 'Windows PC'
    if (d.platform === 'darwin')
      return d.arch === 'arm64' ? 'Mac (Apple Silicon)' : d.arch ? 'Mac (Intel)' : 'Mac'
    if (d.platform === 'linux') return 'Linux PC'
    return null
  }

  const agoText = (secs?: number | null) => {
    if (secs == null) return 'never'
    if (secs < 90) return 'just now'
    if (secs < 3600) return `${Math.round(secs / 60)}m ago`
    if (secs < 86400) return `${Math.round(secs / 3600)}h ago`
    return `${Math.round(secs / 86400)}d ago`
  }

  useEffect(() => {
    const ctrl = new AbortController()
    getSettings(ctrl.signal)
      .then(r => {
        setEnabled(r.settings.draft_confirm_channels ?? [])
        setContactsApps(r.settings.contacts_apps ?? [])
        setMirror({
          slack: !!r.settings.mirror_default_slack,
          teams: !!r.settings.mirror_default_teams,
        })
        setCcEcho(!!r.settings.email_cc_echo)
        setMeetingPrep(r.settings.meeting_prep_threads !== false)
        setNotifyChannels(r.settings.notify_channels ?? {})
        setNotifyEvents(r.settings.notify_events ?? {})
        setShowCost(!!r.settings.show_thread_cost)
        cacheShowThreadCost(r.settings.show_thread_cost)
        setRainbowRoad(r.settings.rainbow_road === true)
        cacheRainbowRoad(r.settings.rainbow_road)
        setNewThread({
          model: r.settings.default_model ?? '',
          selfDriving: !!r.settings.default_self_driving,
        })
        setFullAuto(!!r.settings.selfdrive_full_enabled)
        setCanAutoShip(!!r.can_auto_ship)
        setAutoShip(!!r.settings.auto_ship_own_promotions)
        setModelOptions(r.model_options ?? [])
        setHomepage(r.settings.homepage ?? '')
        cacheHomepage(r.settings.homepage)
        // Intersect the contacts-capable options with connected integrations so
        // we only show toggles for apps the user actually has connected.
        const options = r.contacts_app_options ?? []
        getIntegrations(ctrl.signal)
          .then(p => {
            const connected = new Set(
              (p.rows ?? []).filter(row => row.status === 'connected').map(row => row.slug),
            )
            setContactsCandidates(options.filter(slug => connected.has(slug)))
          })
          .catch(() => {
            // If integrations can't load, fall back to showing all options
            // rather than an empty group.
            if (!ctrl.signal.aborted) setContactsCandidates(options)
          })
      })
      .catch(e => {
        if (!ctrl.signal.aborted)
          setError(e instanceof Error ? e.message : 'Failed to load settings')
      })
    return () => ctrl.abort()
  }, [])

  async function pickStartPage(value: string) {
    if (homepage == null || homepageSaving || value === homepage) return
    const prev = homepage
    setHomepage(value)
    setHomepageSaved(false)
    setHomepageSaving(true)
    setError(null)
    try {
      const r = await updateSettings({ homepage: value })
      setHomepage(r.settings.homepage ?? value)
      cacheHomepage(r.settings.homepage ?? value)
      setHomepageSaved(true)
    } catch (e) {
      setHomepage(prev)
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setHomepageSaving(false)
    }
  }

  async function toggle(key: string) {
    if (!enabled || saving) return
    const nextSet = new Set(enabled)
    if (nextSet.has(key)) nextSet.delete(key)
    else nextSet.add(key)
    // Persist in the fixed priority order (web → slack → teams).
    const next = CHANNELS.map(c => c.key).filter(k => nextSet.has(k))
    setEnabled(next)
    setSaved(false)
    setSaving(true)
    setError(null)
    try {
      const r = await updateSettings({ draft_confirm_channels: next })
      setEnabled(r.settings.draft_confirm_channels ?? next)
      setSaved(true)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setSaving(false)
    }
  }

  async function toggleContactsApp(slug: string) {
    if (!contactsApps || contactsSaving) return
    const nextSet = new Set(contactsApps)
    if (nextSet.has(slug)) nextSet.delete(slug)
    else nextSet.add(slug)
    // Persist in the candidate order for stability.
    const next = contactsCandidates.filter(s => nextSet.has(s))
    setContactsApps(next)
    setContactsSaved(false)
    setContactsSaving(true)
    setError(null)
    try {
      const r = await updateSettings({ contacts_apps: next })
      setContactsApps(r.settings.contacts_apps ?? next)
      setContactsSaved(true)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setContactsSaving(false)
    }
  }

  async function toggleMirror(channel: 'slack' | 'teams') {
    if (!mirror || mirrorSaving) return
    const next = { ...mirror, [channel]: !mirror[channel] }
    setMirror(next)
    setMirrorSaved(false)
    setMirrorSaving(true)
    setError(null)
    const key = channel === 'slack' ? 'mirror_default_slack' : 'mirror_default_teams'
    try {
      const r = await updateSettings({ [key]: next[channel] })
      setMirror({
        slack: !!r.settings.mirror_default_slack,
        teams: !!r.settings.mirror_default_teams,
      })
      setMirrorSaved(true)
    } catch (e) {
      // Roll back the optimistic flip on failure.
      setMirror(mirror)
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setMirrorSaving(false)
    }
  }

  /** Save one new-thread default, rolling the optimistic change back on
   *  failure so the screen never shows a preference the server refused. */
  async function saveNewThread(patch: { model?: string; selfDriving?: boolean }) {
    if (!newThread || newThreadSaving) return
    const next = { ...newThread, ...patch }
    if (next.model === newThread.model && next.selfDriving === newThread.selfDriving) return
    const prev = newThread
    setNewThread(next)
    setNewThreadSaved(false)
    setNewThreadSaving(true)
    setError(null)
    try {
      const r = await updateSettings({
        default_model: next.model,
        default_self_driving: next.selfDriving,
      })
      setNewThread({
        model: r.settings.default_model ?? next.model,
        selfDriving: !!r.settings.default_self_driving,
      })
      setNewThreadSaved(true)
    } catch (e) {
      setNewThread(prev)
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setNewThreadSaving(false)
    }
  }

  /** Hands-free gate. Enabling goes through the risk panel (ack=true rides
   *  along — the server refuses without it); disabling saves directly. */
  async function toggleRainbowRoad() {
    if (rainbowRoad == null || rainbowRoadSaving) return
    const next = !rainbowRoad
    // Optimistic: an open thread behind Settings repaints as you tap.
    setRainbowRoad(next)
    cacheRainbowRoad(next)
    setRainbowRoadSaving(true)
    setError(null)
    try {
      const r = await updateSettings({ rainbow_road: next })
      setRainbowRoad(r.settings.rainbow_road === true)
      cacheRainbowRoad(r.settings.rainbow_road)
    } catch (e) {
      setRainbowRoad(!next)
      cacheRainbowRoad(!next)
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setRainbowRoadSaving(false)
    }
  }

  async function toggleAutoShip() {
    if (autoShip == null || autoShipSaving) return
    const next = !autoShip
    setAutoShip(next)
    setAutoShipSaving(true)
    setError(null)
    try {
      const r = await updateSettings({ auto_ship_own_promotions: next })
      setAutoShip(!!r.settings.auto_ship_own_promotions)
    } catch (e) {
      setAutoShip(!next)
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setAutoShipSaving(false)
    }
  }

  async function saveFullAuto(enable: boolean, ack = false) {
    if (fullAuto == null || fullAutoSaving) return
    if (enable && !ack) {
      setFullAutoAckOpen(true) // show the risks; nothing saved yet
      return
    }
    const prev = fullAuto
    setFullAuto(enable)
    setFullAutoSaving(true)
    setError(null)
    try {
      const r = await updateSettings(
        enable
          ? { selfdrive_full_enabled: true, acknowledge_risks: true }
          : { selfdrive_full_enabled: false },
      )
      setFullAuto(!!r.settings.selfdrive_full_enabled)
      setFullAutoAckOpen(false)
    } catch (e) {
      setFullAuto(prev)
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setFullAutoSaving(false)
    }
  }

  async function toggleMeetingPrep() {
    if (meetingPrep == null || meetingPrepSaving) return
    const next = !meetingPrep
    setMeetingPrep(next)
    setMeetingPrepSaved(false)
    setMeetingPrepSaving(true)
    setError(null)
    try {
      const r = await updateSettings({ meeting_prep_threads: next })
      setMeetingPrep(r.settings.meeting_prep_threads !== false)
      setMeetingPrepSaved(true)
    } catch (e) {
      setMeetingPrep(!next)  // roll the optimistic flip back
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setMeetingPrepSaving(false)
    }
  }

  async function toggleCcEcho() {
    if (ccEcho == null || ccSaving) return
    const next = !ccEcho
    setCcEcho(next)
    setCcSaved(false)
    setCcSaving(true)
    setError(null)
    try {
      const r = await updateSettings({ email_cc_echo: next })
      setCcEcho(!!r.settings.email_cc_echo)
      setCcSaved(true)
    } catch (e) {
      setCcEcho(!next)  // roll the optimistic flip back
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setCcSaving(false)
    }
  }

  /** PATCHing notify_channels/notify_events REPLACES the whole sub-dict
   *  server-side, so every toggle sends the full merged dict back — not just
   *  the one key that changed — with absent keys read as `true` first. */
  async function toggleNotifyChannel(key: string) {
    if (!notifyChannels || notifyChannelsSaving) return
    const current = notifyChannels[key] ?? true
    const next = { ...notifyChannels, [key]: !current }
    const prev = notifyChannels
    setNotifyChannels(next)
    setNotifyChannelsSaved(false)
    setNotifyChannelsSaving(true)
    setError(null)
    try {
      const r = await updateSettings({ notify_channels: next })
      setNotifyChannels(r.settings.notify_channels ?? next)
      setNotifyChannelsSaved(true)
    } catch (e) {
      setNotifyChannels(prev)
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setNotifyChannelsSaving(false)
    }
  }

  async function toggleNotifyEvent(key: string) {
    if (!notifyEvents || notifyEventsSaving) return
    const current = notifyEvents[key] ?? true
    const next = { ...notifyEvents, [key]: !current }
    const prev = notifyEvents
    setNotifyEvents(next)
    setNotifyEventsSaved(false)
    setNotifyEventsSaving(true)
    setError(null)
    try {
      const r = await updateSettings({ notify_events: next })
      setNotifyEvents(r.settings.notify_events ?? next)
      setNotifyEventsSaved(true)
    } catch (e) {
      setNotifyEvents(prev)
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setNotifyEventsSaving(false)
    }
  }

  async function toggleShowCost() {
    if (showCost == null || showCostSaving) return
    const next = !showCost
    setShowCost(next)
    // Flip the cached copy immediately: the task list behind this page
    // subscribes to it, so the badges appear/disappear as you tap rather than
    // on the next load. Rolled back with the state if the save fails.
    cacheShowThreadCost(next)
    setShowCostSaved(false)
    setShowCostSaving(true)
    setError(null)
    try {
      const r = await updateSettings({ show_thread_cost: next })
      setShowCost(!!r.settings.show_thread_cost)
      cacheShowThreadCost(r.settings.show_thread_cost)
      setShowCostSaved(true)
    } catch (e) {
      setShowCost(!next)
      cacheShowThreadCost(!next)
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setShowCostSaving(false)
    }
  }

  // One row of the Start page radiogroup. Tabs and apps are the same choice
  // with the same shape, so they share this rather than two near-copies.
  function startPageRow(value: string, label: string, hint?: string) {
    const on = homepage === value
    return (
      <button
        type="button"
        role="radio"
        aria-checked={on}
        disabled={homepageSaving}
        onClick={() => pickStartPage(value)}
        className={clsx(
          'flex w-full items-center justify-between gap-3 py-3 text-left',
          homepageSaving && 'opacity-60',
        )}
      >
        <span className="min-w-0">
          <span className="block truncate text-[14px] font-medium text-ink">{label}</span>
          {hint && <span className="mt-0.5 block text-[12px] text-ink-muted">{hint}</span>}
        </span>
        <span
          className={clsx(
            'flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-full border transition-colors',
            on ? 'border-echo bg-echo' : 'border-line bg-paper',
          )}
        >
          {on && <span className="h-2 w-2 rounded-full bg-white" />}
        </span>
      </button>
    )
  }

  // An app you chose and have since lost access to (or whose page was removed)
  // would otherwise leave EVERY row unselected, which reads as a broken screen
  // rather than a stale choice. Show it, named by its slug, so the setting you
  // actually have is visible and changeable.
  const orphanApp =
    startAppsLoaded &&
    homepage &&
    homepage.startsWith('app:') &&
    !startApps.some(a => a.value === homepage)
      ? homepage
      : null

  return (
    <>
      <div className="max-w-[40rem]">
        {pane === 'general' && (
        <section className="rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">Start page</h2>
          <p className="mt-1 text-[13px] text-ink-muted">
            Where Neo opens when you launch the app. Deep links and reloads keep
            their page; this only picks the surface a fresh visit lands on.
          </p>

          {homepage == null ? (
            <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
          ) : (
            <ul className="mt-4 divide-y divide-line" role="radiogroup" aria-label="Start page">
              {HOMEPAGE_TABS.filter(t => !t.adminOnly || isAdmin).map(t => (
                <li key={t.value}>{startPageRow(t.value, t.label)}</li>
              ))}
              {(startApps.length > 0 || orphanApp) && (
                // Decoration, not a choice: a non-radio child of a radiogroup
                // gets announced as an empty option, so hide it from AT. The
                // rows below name themselves.
                <li className="pt-4" role="presentation">
                  <p className="text-[12px] font-medium uppercase tracking-wide text-ink-muted">
                    Your apps
                  </p>
                </li>
              )}
              {startApps.map(a => (
                <li key={a.value}>{startPageRow(a.value, a.label)}</li>
              ))}
              {orphanApp && (
                <li key={orphanApp}>
                  {startPageRow(
                    orphanApp,
                    orphanApp.slice(4),
                    'Not available to you anymore — pick another start page.',
                  )}
                </li>
              )}
            </ul>
          )}

          <p className="mt-3 h-4 text-[12px] text-sage-deep">{homepageSaved ? 'Saved' : ''}</p>
        </section>
        )}

        {pane === 'general' && (
        <section className="mt-6 rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">Appearance</h2>
          <p className="mt-1 text-[13px] text-ink-muted">
            The theme for the whole app. System follows your device's light or
            dark setting. This is saved on this device, so it doesn't carry over
            to your phone or another browser.
          </p>
          <div className="mt-4">
            <ThemeToggle size="md" />
          </div>
        </section>
        )}

        {pane === 'email' && (
        <section className="mt-6 rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">Email draft confirmations</h2>
          <p className="mt-1 text-[13px] text-ink-muted">
            When Neo drafts an email reply for you, it confirms with you before
            sending — on your enabled channels below, in priority order. If none
            apply, it falls back to email.
          </p>

          {error && (
            <p className="mt-3 rounded-card bg-red-500/10 px-3 py-2 text-[13px] text-red-600">
              {error}
            </p>
          )}

          {!enabled ? (
            <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
          ) : (
            <ul className="mt-4 divide-y divide-line">
              {CHANNELS.map(c => {
                const on = enabled.includes(c.key)
                const priority = on ? enabled.indexOf(c.key) + 1 : null
                return (
                  <li key={c.key} className="flex items-center justify-between gap-3 py-3">
                    <div className="min-w-0">
                      <span className="flex items-center gap-2 text-[14px] font-medium text-ink">
                        {c.label}
                        {priority != null && (
                          <span className="rounded-pill bg-bubble px-1.5 py-0.5 text-[10px] font-semibold text-ink-soft tnum">
                            #{priority}
                          </span>
                        )}
                      </span>
                      <p className="text-[12px] text-ink-muted">{c.desc}</p>
                    </div>
                    <button
                      type="button"
                      role="switch"
                      aria-checked={on}
                      aria-label={`${c.label} draft confirmations`}
                      disabled={saving}
                      onClick={() => toggle(c.key)}
                      className={clsx(
                        'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                        on ? 'bg-echo' : 'bg-line',
                        saving && 'opacity-60',
                      )}
                    >
                      <span
                        className={clsx(
                          'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                          on ? 'translate-x-6' : 'translate-x-1',
                        )}
                      />
                    </button>
                  </li>
                )
              })}
              <li className="flex items-center justify-between gap-3 py-3">
                <div>
                  <span className="text-[14px] font-medium text-ink">Email</span>
                  <p className="text-[12px] text-ink-muted">
                    Always on — used when none of your chat channels apply.
                  </p>
                </div>
                <span className="text-[11px] font-medium text-ink-muted">Fallback</span>
              </li>
            </ul>
          )}

          <p className="mt-3 h-4 text-[12px] text-sage-deep">{saved ? 'Saved' : ''}</p>
        </section>
        )}

        {pane === 'general' && <PhoneSettings />}
        {pane === 'general' && <HandsFreeSettings />}
        {pane === 'general' && <ViewportReadout />}
        {pane === 'general' && <PhoneNumbersSettings />}
        {pane === 'general' && <TextMessagingSettings />}

        {pane === 'threads' && (
        <section className="mt-6 rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">Meeting prep threads</h2>
          {meetingPrep == null ? (
            <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
          ) : (
            <ul className="mt-4 divide-y divide-line">
              <li className="flex items-center justify-between gap-3 py-3">
                <div className="min-w-0">
                  <span className="text-[14px] font-medium text-ink">Meeting prep threads</span>
                  <p className="text-[12px] text-ink-muted">
                    Automatically start a prep thread with a brief before each upcoming calendar meeting
                  </p>
                </div>
                <button
                  type="button"
                  role="switch"
                  aria-checked={meetingPrep}
                  aria-label="Meeting prep threads"
                  disabled={meetingPrepSaving}
                  onClick={toggleMeetingPrep}
                  className={clsx(
                    'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                    meetingPrep ? 'bg-echo' : 'bg-line',
                    meetingPrepSaving && 'opacity-60',
                  )}
                >
                  <span
                    className={clsx(
                      'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                      meetingPrep ? 'translate-x-6' : 'translate-x-1',
                    )}
                  />
                </button>
              </li>
            </ul>
          )}
          <p className="mt-3 h-4 text-[12px] text-sage-deep">{meetingPrepSaved ? 'Saved' : ''}</p>
        </section>
        )}

        {pane === 'threads' && (
        <section className="mt-6 rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">Thread cost</h2>
          <p className="mt-1 text-[13px] text-ink-muted">
            Neo always tracks what a thread has cost to run. This decides
            whether you see it: a small dollar amount in the thread header and
            on each row of your task list. Off unless you want it.
          </p>

          {showCost == null ? (
            <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
          ) : (
            <ul className="mt-4 divide-y divide-line">
              <li className="flex items-center justify-between gap-3 py-3">
                <div className="min-w-0">
                  <span className="text-[14px] font-medium text-ink">Show thread cost</span>
                  <p className="text-[12px] text-ink-muted">
                    Display running spend on threads and task-list rows
                  </p>
                </div>
                <button
                  type="button"
                  role="switch"
                  aria-checked={showCost}
                  aria-label="Show thread cost"
                  disabled={showCostSaving}
                  onClick={toggleShowCost}
                  className={clsx(
                    'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                    showCost ? 'bg-echo' : 'bg-line',
                    showCostSaving && 'opacity-60',
                  )}
                >
                  <span
                    className={clsx(
                      'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                      showCost ? 'translate-x-6' : 'translate-x-1',
                    )}
                  />
                </button>
              </li>
            </ul>
          )}

          <p className="mt-3 h-4 text-[12px] text-sage-deep">{showCostSaved ? 'Saved' : ''}</p>
        </section>
        )}

        {pane === 'threads' && <ReminderSettings />}

        {pane === 'threads' && (
        <section className="mt-6 rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">Contacts sources</h2>
          <p className="mt-1 text-[13px] text-ink-muted">
            When you edit a draft's recipients, Neo suggests contacts from these
            connected apps. Only apps you've connected appear here.
          </p>

          {contactsApps == null ? (
            <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
          ) : contactsCandidates.length === 0 ? (
            <p className="mt-4 text-[13px] text-ink-muted">
              No contacts-capable apps are connected yet.
            </p>
          ) : (
            <ul className="mt-4 divide-y divide-line">
              {contactsCandidates.map(slug => {
                const on = contactsApps.includes(slug)
                const label = CONTACTS_APP_LABELS[slug] ?? slug
                return (
                  <li key={slug} className="flex items-center justify-between gap-3 py-3">
                    <div className="min-w-0">
                      <span className="text-[14px] font-medium text-ink">{label}</span>
                    </div>
                    <button
                      type="button"
                      role="switch"
                      aria-checked={on}
                      aria-label={`${label} contacts source`}
                      disabled={contactsSaving}
                      onClick={() => toggleContactsApp(slug)}
                      className={clsx(
                        'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                        on ? 'bg-echo' : 'bg-line',
                        contactsSaving && 'opacity-60',
                      )}
                    >
                      <span
                        className={clsx(
                          'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                          on ? 'translate-x-6' : 'translate-x-1',
                        )}
                      />
                    </button>
                  </li>
                )
              })}
            </ul>
          )}

          <p className="mt-3 h-4 text-[12px] text-sage-deep">{contactsSaved ? 'Saved' : ''}</p>
        </section>
        )}

        {pane === 'email' && (
        <section className="mt-6 rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">Email Cc</h2>
          <p className="mt-1 text-[13px] text-ink-muted">
            Emails Neo drafts for you go out to the people on the thread and
            nobody else. Turn this on to keep the assistant's mailbox on the Cc, so
            Neo stays on the thread and picks up the replies.
          </p>

          {ccEcho == null ? (
            <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
          ) : (
            <ul className="mt-4 divide-y divide-line">
              <li className="flex items-center justify-between gap-3 py-3">
                <div className="min-w-0">
                  <span className="text-[14px] font-medium text-ink">Cc Neo on my drafts</span>
                  <p className="text-[12px] text-ink-muted">
                    Add the assistant's mailbox to the Cc of every email Neo drafts for me
                  </p>
                </div>
                <button
                  type="button"
                  role="switch"
                  aria-checked={ccEcho}
                  aria-label="Cc Neo on my drafts"
                  disabled={ccSaving}
                  onClick={toggleCcEcho}
                  className={clsx(
                    'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                    ccEcho ? 'bg-echo' : 'bg-line',
                    ccSaving && 'opacity-60',
                  )}
                >
                  <span
                    className={clsx(
                      'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                      ccEcho ? 'translate-x-6' : 'translate-x-1',
                    )}
                  />
                </button>
              </li>
            </ul>
          )}

          <p className="mt-3 h-4 text-[12px] text-sage-deep">{ccSaved ? 'Saved' : ''}</p>
        </section>
        )}

        {pane === 'email' && <EmailFootersSettings />}

        {pane === 'notifications' && (
        <section className="mb-6 rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">Finish setting up Neo</h2>
          <p className="mt-1 mb-3 text-[13px] text-ink-muted">
            What this browser and your Neo desktop app still need. Each one fails
            silently when it's missing.
          </p>
          <SetupChecklistPane />
        </section>
        )}

        {pane === 'notifications' && (
        <section className="rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">Channels</h2>
          <p className="mt-1 text-[13px] text-ink-muted">
            Where Neo sends a notification. Every channel starts on; turn one
            off any time. A channel you haven't connected shows up here as
            soon as you do.
          </p>

          {notifyChannels == null || notifyAvailable == null ? (
            <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
          ) : (
            <ul className="mt-4 divide-y divide-line">
              {NOTIFY_CHANNEL_ROWS.map(c => {
                const alwaysOn = c.key === 'inapp'
                const available = alwaysOn ? true : !!notifyAvailable[c.key]
                const on = notifyChannels[c.key] ?? true
                return (
                  <li key={c.key} className="flex items-center justify-between gap-3 py-3">
                    <div className="flex min-w-0 items-center gap-3">
                      <span
                        className={clsx(
                          'flex h-8 w-8 shrink-0 items-center justify-center rounded-pill',
                          available ? 'bg-bubble' : 'bg-line',
                        )}
                      >
                        <c.Icon size={15} weight="bold" className={available ? 'text-ink-soft' : 'text-ink-muted/60'} />
                      </span>
                      <div className="min-w-0">
                        <span className={clsx('block text-[14px] font-medium', available ? 'text-ink' : 'text-ink-muted')}>
                          {c.label}
                        </span>
                        <span className="block truncate text-2xs text-ink-muted">{c.desc}</span>
                      </div>
                    </div>

                    {alwaysOn ? (
                      <span className="shrink-0 rounded-pill bg-bubble px-2.5 py-1 text-2xs font-medium uppercase tracking-wide text-ink-muted">
                        Always on
                      </span>
                    ) : !available ? (
                      <Link
                        to="/integrations"
                        className="inline-flex shrink-0 items-center gap-1 rounded-pill border border-line px-2.5 py-1 text-2xs font-medium text-echo-deep hover:bg-bubble"
                      >
                        <LinkIcon size={11} weight="bold" />
                        Connect
                      </Link>
                    ) : (
                      <button
                        type="button"
                        role="switch"
                        aria-checked={on}
                        aria-label={`${c.label} notifications`}
                        disabled={notifyChannelsSaving}
                        onClick={() => toggleNotifyChannel(c.key)}
                        className={clsx(
                          'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                          on ? 'bg-echo' : 'bg-line',
                          notifyChannelsSaving && 'opacity-60',
                        )}
                      >
                        <span
                          className={clsx(
                            'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                            on ? 'translate-x-6' : 'translate-x-1',
                          )}
                        />
                      </button>
                    )}
                  </li>
                )
              })}
            </ul>
          )}

          <p className="mt-3 h-4 text-[12px] text-sage-deep">{notifyChannelsSaved ? 'Saved' : ''}</p>
        </section>
        )}

        {pane === 'notifications' && (
        <section className="mt-6 rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">What to notify me about</h2>
          <p className="mt-1 text-[13px] text-ink-muted">
            Applies across every channel you have turned on above.
          </p>

          {notifyEvents == null ? (
            <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
          ) : (
            <ul className="mt-4 divide-y divide-line">
              {NOTIFY_EVENT_ROWS.map(e => {
                const on = notifyEvents[e.key] ?? true
                return (
                  <li key={e.key} className="flex items-center justify-between gap-3 py-3">
                    <div className="flex min-w-0 items-center gap-3">
                      <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-pill bg-bubble">
                        <e.Icon size={15} weight="bold" className="text-ink-soft" />
                      </span>
                      <div className="min-w-0">
                        <span className="block text-[14px] font-medium text-ink">{e.label}</span>
                        <span className="block truncate text-2xs text-ink-muted">{e.desc}</span>
                      </div>
                    </div>
                    <button
                      type="button"
                      role="switch"
                      aria-checked={on}
                      aria-label={`${e.label} notifications`}
                      disabled={notifyEventsSaving}
                      onClick={() => toggleNotifyEvent(e.key)}
                      className={clsx(
                        'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                        on ? 'bg-echo' : 'bg-line',
                        notifyEventsSaving && 'opacity-60',
                      )}
                    >
                      <span
                        className={clsx(
                          'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                          on ? 'translate-x-6' : 'translate-x-1',
                        )}
                      />
                    </button>
                  </li>
                )
              })}
            </ul>
          )}

          <p className="mt-3 h-4 text-[12px] text-sage-deep">{notifyEventsSaved ? 'Saved' : ''}</p>
        </section>
        )}

        {pane === 'threads' && (
        <section className="mt-6 rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">New thread defaults</h2>
          <p className="mt-1 text-[13px] text-ink-muted">
            What a thread you start begins with. Both are still per-thread
            controls — change either one from the thread header any time; this
            is just where it starts.
          </p>

          {newThread == null ? (
            <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
          ) : (
            <>
              {/* An older server (or a cached bundle mid-deploy) sends no
                  model list; show the wheel alone rather than an empty
                  "Model" heading with nothing under it. */}
              {modelOptions.length > 0 && (
              <>
              <p className="mt-4 text-[12px] font-medium uppercase tracking-wide text-ink-muted">
                Model
              </p>
              <ul className="mt-1 divide-y divide-line" role="radiogroup" aria-label="Default model for new threads">
                {modelRows.rows.filter(m => !m.legacy || moreModels || m.id === modelRows.selected).map(m => {
                  const on = modelRows.selected === m.id
                  return (
                    <li key={m.id || 'default'}>
                      <button
                        type="button"
                        role="radio"
                        aria-checked={on}
                        disabled={newThreadSaving}
                        onClick={() => saveNewThread({ model: m.id })}
                        className={clsx(
                          'flex w-full items-center justify-between gap-3 py-3 text-left',
                          newThreadSaving && 'opacity-60',
                        )}
                      >
                        <span className="min-w-0">
                          <span className="block truncate text-[14px] font-medium text-ink">
                            {m.label}
                          </span>
                          {m.sub && (
                            <span className="mt-0.5 block text-[12px] text-ink-muted">{m.sub}</span>
                          )}
                        </span>
                        <span
                          className={clsx(
                            'flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-full border transition-colors',
                            on ? 'border-echo bg-echo' : 'border-line bg-paper',
                          )}
                        >
                          {on && <span className="h-2 w-2 rounded-full bg-white" />}
                        </span>
                      </button>
                    </li>
                  )
                })}
              </ul>
              {modelRows.rows.some(m => m.legacy) && (
                <button
                  type="button"
                  aria-expanded={moreModels}
                  onClick={() => setMoreModels(v => !v)}
                  className="flex w-full items-center gap-1.5 border-t border-line py-3 text-left text-[13px] font-medium text-ink-muted hover:text-ink"
                >
                  {moreModels ? <CaretDown size={11} weight="bold" /> : <CaretRight size={11} weight="bold" />}
                  More models
                </button>
              )}
              </>
              )}

              <ul className="mt-4 divide-y divide-line border-t border-line">
                <li className="flex items-center justify-between gap-3 py-3">
                  <div className="min-w-0">
                    <span className="text-[14px] font-medium text-ink">Autopilot</span>
                    <p className="text-[12px] text-ink-muted">
                      Start new threads with the steering wheel on, so Neo keeps
                      suggesting the next step for you to approve
                    </p>
                  </div>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={newThread.selfDriving}
                    aria-label="Start new threads with autopilot on"
                    disabled={newThreadSaving}
                    onClick={() => saveNewThread({ selfDriving: !newThread.selfDriving })}
                    className={clsx(
                      'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                      newThread.selfDriving ? 'bg-echo' : 'bg-line',
                      newThreadSaving && 'opacity-60',
                    )}
                  >
                    <span
                      className={clsx(
                        'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                        newThread.selfDriving ? 'translate-x-6' : 'translate-x-1',
                      )}
                    />
                  </button>
                </li>
                <li className="py-3">
                  <div className="flex items-center justify-between gap-3">
                    <div className="min-w-0">
                      <span className="text-[14px] font-medium text-ink">
                        Full Autopilot
                      </span>
                      <p className="text-[12px] text-ink-muted">
                        Off by default. When on, you can arm a thread so Neo{' '}
                        <strong>sends its suggested replies as you</strong>{' '}
                        without a tap. Outward actions (email, purchases,
                        deploys) always still wait for your approval.
                      </p>
                    </div>
                    <button
                      type="button"
                      role="switch"
                      aria-checked={!!fullAuto}
                      aria-label="Allow Full Autopilot for my account"
                      disabled={fullAuto == null || fullAutoSaving}
                      onClick={() =>
                        fullAuto ? saveFullAuto(false) : saveFullAuto(true)
                      }
                      className={clsx(
                        'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                        fullAuto ? 'bg-echo' : 'bg-line',
                        (fullAuto == null || fullAutoSaving) && 'opacity-60',
                      )}
                    >
                      <span
                        className={clsx(
                          'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                          fullAuto ? 'translate-x-6' : 'translate-x-1',
                        )}
                      />
                    </button>
                  </div>
                  {fullAutoAckOpen && !fullAuto && (
                    <div className="mt-3 rounded-card border border-amber/40 bg-amber/5 p-3">
                      <p className="text-[13px] font-medium text-ink">
                        Know the risks before turning this on
                      </p>
                      <ul className="mt-1.5 list-disc space-y-1 pl-4 text-[12px] text-ink-soft">
                        <li>
                          Messages send <strong>in your name without your
                          review</strong>. Recipients can't tell them from
                          ones you typed.
                        </li>
                        <li>
                          Neo can misread context and send something you
                          wouldn't have, and a sent message can't be unsent.
                        </li>
                        <li>
                          Approvals, purchases, emails and anything outward
                          still require your tap, but the conversation itself
                          moves without you watching.
                        </li>
                      </ul>
                      <div className="mt-3 flex items-center gap-2">
                        <AccentButton accent="echo" weight="medium" className="px-3 text-[13px]" disabled={fullAutoSaving}
                          onClick={() => saveFullAuto(true, true)}>
                          I understand the risks - turn on
                        </AccentButton>
                        <button
                          type="button"
                          onClick={() => setFullAutoAckOpen(false)}
                          className="rounded-pill px-3 py-1.5 text-[13px] text-ink-muted hover:bg-bubble"
                        >
                          Cancel
                        </button>
                      </div>
                    </div>
                  )}
                  {/* Sub-setting of Full Autopilot: indented under it, and
                      inert while Full Autopilot is off. */}
                  <div className="mt-3 ml-4 flex items-center justify-between gap-3 border-l-2 border-line pl-3">
                    <div className="min-w-0">
                      <span className={clsx('text-[14px] font-medium', fullAuto ? 'text-ink' : 'text-ink-muted')}>
                        Rainbow road
                      </span>
                      <p className="text-[12px] text-ink-muted">
                        Off by default. Plays a rolling rainbow behind the
                        messages while a thread is in Full Autopilot. The
                        rainbow steering wheel shows the mode either way.
                      </p>
                    </div>
                    <button
                      type="button"
                      role="switch"
                      aria-checked={!!rainbowRoad}
                      aria-label="Rainbow road behind Full Autopilot threads"
                      disabled={!fullAuto || rainbowRoad == null || rainbowRoadSaving}
                      onClick={() => void toggleRainbowRoad()}
                      className={clsx(
                        'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                        rainbowRoad && fullAuto ? 'bg-echo' : 'bg-line',
                        (!fullAuto || rainbowRoad == null || rainbowRoadSaving) && 'opacity-60',
                      )}
                    >
                      <span
                        className={clsx(
                          'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                          rainbowRoad && fullAuto ? 'translate-x-6' : 'translate-x-1',
                        )}
                      />
                    </button>
                  </div>
                </li>
                {canAutoShip && (
                  <li className="py-3">
                    <div className="flex items-center justify-between gap-3">
                      <div className="min-w-0">
                        <span className="text-[14px] font-medium text-ink">
                          Auto-ship my promotions
                        </span>
                        <p className="text-[12px] text-ink-muted">
                          Super admin only. When on, Neo approves the
                          waiting Approve &amp; ship cards in <strong>threads
                          you own</strong> in one batch (batch size and wait
                          are on the Approve &amp; ship page), so you don't
                          have to tap. Every gate still runs (tests,
                          Authorized-By, health check with automatic
                          rollback), and each thread says it was auto-shipped.
                        </p>
                      </div>
                      <button
                        type="button"
                        role="switch"
                        aria-checked={!!autoShip}
                        aria-label="Auto-ship my promotions"
                        disabled={autoShip == null || autoShipSaving}
                        onClick={toggleAutoShip}
                        className={clsx(
                          'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                          autoShip ? 'bg-echo' : 'bg-line',
                          (autoShip == null || autoShipSaving) && 'opacity-60',
                        )}
                      >
                        <span
                          className={clsx(
                            'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                            autoShip ? 'translate-x-6' : 'translate-x-1',
                          )}
                        />
                      </button>
                    </div>
                  </li>
                )}
              </ul>
            </>
          )}

          <p className="mt-3 h-4 text-[12px] text-sage-deep">{newThreadSaved ? 'Saved' : ''}</p>
        </section>
        )}

        {pane === 'threads' && (
        <section className="mt-6 rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">Mirror threads by default</h2>
          <p className="mt-1 text-[13px] text-ink-muted">
            Automatically connect new threads to these channels, so what you work
            on here also shows up there. You can still connect or disconnect any
            channel per-thread from the thread header.
          </p>

          {mirror == null ? (
            <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
          ) : (
            <ul className="mt-4 divide-y divide-line">
              {([
                { key: 'slack' as const, label: 'Slack', desc: 'Mirror my threads to Slack by default' },
                { key: 'teams' as const, label: 'Teams', desc: 'Mirror my threads to Teams by default' },
              ]).map(m => {
                const on = mirror[m.key]
                return (
                  <li key={m.key} className="flex items-center justify-between gap-3 py-3">
                    <div className="min-w-0">
                      <span className="text-[14px] font-medium text-ink">{m.label}</span>
                      <p className="text-[12px] text-ink-muted">{m.desc}</p>
                    </div>
                    <button
                      type="button"
                      role="switch"
                      aria-checked={on}
                      aria-label={m.desc}
                      disabled={mirrorSaving}
                      onClick={() => toggleMirror(m.key)}
                      className={clsx(
                        'relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
                        on ? 'bg-echo' : 'bg-line',
                        mirrorSaving && 'opacity-60',
                      )}
                    >
                      <span
                        className={clsx(
                          'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                          on ? 'translate-x-6' : 'translate-x-1',
                        )}
                      />
                    </button>
                  </li>
                )
              })}
            </ul>
          )}

          <p className="mt-3 h-4 text-[12px] text-sage-deep">{mirrorSaved ? 'Saved' : ''}</p>
        </section>
        )}

        {pane === 'desktop' && <DesktopAppPane />}

        {pane === 'devices' && <DeviceDownloads />}

        {pane === 'devices' && (
        <section className="mt-6 rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">Connected devices</h2>
          <p className="mt-1 text-[13px] text-ink-muted">
            Macs and PCs running the Neo desktop app. A device with its bridge ready
            can run browser sign-ins and automations on its own home IP.
          </p>
          {devices === null ? (
            <p className="mt-3 text-[13px] text-ink-muted">Loading…</p>
          ) : devices.length === 0 ? (
            <NoDevicesYet />
          ) : (
            <ul className="mt-3 divide-y divide-line">
              {devices.map(d => (
                // Stacked on phones, side by side from sm: up. In one row on a
                // phone the shrink-0 buttons took the width and squeezed the
                // details + permission toggles into a one-word column.
                <li key={d.label} className="flex flex-col gap-3 py-3 sm:flex-row sm:items-start sm:justify-between">
                  <div className="min-w-0 flex-1">
                    <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[13.5px] font-medium text-ink">
                      <span
                        className={clsx(
                          'inline-block h-2 w-2 shrink-0 rounded-full',
                          d.bridge_ready && deviceRunning(d) ? 'bg-sage-deep' : deviceRunning(d) ? 'bg-amber' : 'bg-line',
                        )}
                      />
                      <span className="truncate">{d.label}</span>
                      {d.version && (
                        <span
                          className={clsx(
                            'shrink-0 rounded-pill border px-1.5 py-0.5 text-[10.5px] font-normal',
                            d.update_available
                              ? 'border-amber text-amber'
                              : 'border-line text-ink-muted',
                          )}
                        >
                          v{d.version}
                          {d.update_available && d.latest_version
                            ? ` → ${d.latest_version}`
                            : ''}
                        </span>
                      )}
                    </p>
                    <p className="mt-0.5 text-[12px] text-ink-muted">
                      {deviceKind(d) ? `${deviceKind(d)} · ` : ''}
                      {!deviceRunning(d)
                        ? 'Not running'
                        : d.bridge_ready
                        ? 'Bridge ready'
                        : d.bridge_error
                            ? `App online — bridge error: ${d.bridge_error}`
                            : d.bridge_running === false
                              ? 'App online — bridge off'
                              : 'App online'}
                      {' · last checked in '}
                      {agoText(d.seconds_ago)}
                      {d.paired_at ? ` · paired ${d.paired_at.slice(0, 10)}` : ''}
                    </p>
                    {d.bridge_recovery?.state && (
                      <p className="mt-0.5 text-[12px] text-amber">
                        {d.bridge_recovery.state === 'down' ? 'Browser down' : 'Browser recovering'}
                        {` (attempt ${d.bridge_recovery.failures ?? '?'}`}
                        {d.bridge_recovery.step ? `, last step: ${recoveryStepText(d.bridge_recovery.step)}` : ''}
                        {d.bridge_recovery.retryInSecs != null ? `, next try in ${d.bridge_recovery.retryInSecs}s` : ''}
                        {')'}
                        {d.bridge_recovery.reason ? `: ${d.bridge_recovery.reason}` : ''}
                      </p>
                    )}
                    {(d.command_pending || commandState[d.label] || d.command_result) && (
                      <p className="mt-0.5 text-[12px] text-ink-muted">
                        {commandState[d.label]?.startsWith('failed:')
                          ? `Could not send ${commandText(commandState[d.label].slice(7))}.`
                          : d.command_pending
                            ? `${commandText(d.command_pending.cmd)} ${d.command_pending.delivered ? 'sent, running…' : 'queued for the next check-in.'}`
                            : commandState[d.label]?.startsWith('queued:')
                              ? `${commandText(commandState[d.label].slice(7))} queued for the next check-in.`
                              : d.command_result
                                ? `${commandText(d.command_result.cmd)} ${d.command_result.ok ? 'ran' : `failed: ${d.command_result.error || 'unknown error'}`}${d.command_result.at ? ` · ${d.command_result.at.slice(0, 16).replace('T', ' ')} UTC` : ''}.`
                                : null}
                      </p>
                    )}
                    {d.bridge_insecure && (
                      <p className="mt-0.5 text-[12px] text-amber">
                        Update the Neo app on this computer: its browser connection isn't locked.
                      </p>
                    )}
                    {d.imessage?.supported && (
                      <p
                        className={clsx(
                          'mt-0.5 text-[12px]',
                          d.imessage.lastError || d.imessage_warning
                            ? 'text-amber'
                            : 'text-ink-muted',
                        )}
                      >
                        {d.imessage.lastError
                          ? `iMessage relay: ${d.imessage.lastError}`
                          : d.imessage_warning
                            ? `iMessage relay: ${d.imessage_warning}`
                          : d.imessage.running
                            ? `iMessage relay on${
                                d.imessage.lastSyncAt
                                  ? ` · last sync ${agoText(
                                      Math.max(
                                        0,
                                        Math.round((Date.now() - d.imessage.lastSyncAt) / 1000),
                                      ),
                                    )}`
                                  : ' · no sync yet'
                              }`
                            : 'iMessage relay off'}
                      </p>
                    )}
                    {d.update_available && (
                      <p className="mt-0.5 text-[12px] text-amber">
                        {d.updating
                          ? `Installing ${d.latest_version}…`
                          : updatingDevice[d.label] === 'queued' || d.update_queued
                            ? d.online
                              ? `Update to ${d.latest_version} queued. It installs within a minute and the app relaunches.`
                              : `Update to ${d.latest_version} queued. Neo isn't running on this computer, so it installs the next time Neo opens there (within 24 hours).`
                            : d.update_error
                              ? `Update ${d.latest_version} failed: ${d.update_error}`
                              : d.update_hold
                                ? `Neo ${d.latest_version} is available — the app is holding it because ${d.update_hold}.`
                                : `Neo ${d.latest_version} is available.`}
                      </p>
                    )}
                    <DevicePermissions label={d.label} />
                    <DeviceShares label={d.label} />
                  </div>
                  <div className="flex shrink-0 flex-wrap items-center gap-2">
                  {d.update_available && !d.updating && (
                    <button
                      type="button"
                      // NOT disabled when offline: a disabled button
                      // has no tooltip on a touch screen, so the tap did nothing
                      // and read as broken. Offline taps queue for the next launch.
                      disabled={updatingDevice[d.label] === 'sending'}
                      onClick={() => void updateDevice(d.label)}
                      className={clsx(
                        'shrink-0 rounded-pill border px-3 py-1.5 text-[12px] font-medium transition-colors',
                        updatingDevice[d.label] === 'failed'
                          ? 'border-red text-red'
                          : 'border-amber text-amber hover:bg-amber hover:text-on-amber',
                        updatingDevice[d.label] === 'sending' && 'cursor-not-allowed opacity-50',
                      )}
                      title={
                        d.online
                          ? `Install Neo ${d.latest_version} on this device now`
                          : `Neo isn't running on this device. Tap to install ${d.latest_version} the next time it opens.`
                      }
                    >
                      {updatingDevice[d.label] === 'sending'
                        ? 'Asking…'
                        : updatingDevice[d.label] === 'queued' || d.update_queued
                          ? 'Queued'
                          : updatingDevice[d.label] === 'failed'
                            ? 'Retry update'
                            : d.online
                              ? `Update to ${d.latest_version}`
                              : `Update when online`}
                    </button>
                  )}
                  {d.commands_supported && deviceRunning(d) &&
                    (
                      [
                        ['restart_browser', 'Restart browser', 'Close and relaunch the browser Neo drives on this computer'],
                        ['reset_browser_profile', 'Reset browser', 'Clear crash-prone browser state (sign-ins are kept) and relaunch it'],
                        ['relaunch_app', 'Relaunch app', 'Quit and reopen the Neo app on this computer'],
                      ] as const
                    ).map(([cmd, text, title]) => (
                      <button
                        key={cmd}
                        type="button"
                        title={title}
                        disabled={commandState[d.label] === `sending:${cmd}`}
                        onClick={() => void sendDeviceCommand(d.label, cmd)}
                        className={clsx(
                          'shrink-0 rounded-pill border px-3 py-1.5 text-[12px] font-medium transition-colors',
                          'border-line text-ink-soft hover:border-ink hover:text-ink',
                          commandState[d.label] === `sending:${cmd}` && 'cursor-not-allowed opacity-50',
                        )}
                      >
                        {commandState[d.label] === `sending:${cmd}` ? 'Asking…' : text}
                      </button>
                    ))}
                  <button
                    type="button"
                    onClick={() => void unpair(d.label)}
                    onBlur={() => setUnpairing(u => (u === d.label ? null : u))}
                    className={clsx(
                      'shrink-0 rounded-pill border px-3 py-1.5 text-[12px] font-medium transition-colors',
                      unpairing === d.label
                        ? 'border-red bg-red text-on-red'
                        : 'border-line text-ink-soft hover:border-ink hover:text-ink',
                    )}
                  >
                    {unpairing === d.label ? 'Confirm unpair' : 'Unpair'}
                  </button>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>
        )}


        {pane === 'general' && (
        <section className="mt-6 rounded-card border border-line bg-paper p-5">
          <h2 className="text-[15px] font-medium text-ink">App tour</h2>
          <p className="mt-1 text-[13px] text-ink-muted">
            Replay the quick intro to Home, Tasks, Skills, and Connections.
          </p>
          <button
            type="button"
            onClick={() => window.dispatchEvent(new Event(TOUR_REPLAY_EVENT))}
            className="mt-3 rounded-pill border border-line px-3 py-1.5 text-[13px] font-medium text-ink-soft transition-colors hover:border-ink hover:text-ink"
          >
            Replay tour
          </button>
        </section>
        )}

        {pane === 'general' && <AiCompaniesSettings />}
        {pane === 'general' && <DeleteAccount />}
      </div>
    </>
  )
}
