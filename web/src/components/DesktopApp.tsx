import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { AppleLogo, WindowsLogo, AndroidLogo, Plugs } from '@phosphor-icons/react'
import { AccentButton } from './ui'
import { detectPlatform, hasNativeApp, isNativeShell, type ClientPlatform } from '../lib/platform'

/**
 * Settings → Desktop app: installing Neo desktop is
 * one click in your own Neo.
 *
 * The files come from THIS server (/static/desktop/, reported by
 * /static/desktop/available.json); the pane renders nothing download-shaped
 * when the server has none. The app itself is neutral: "Connect this Mac"
 * (or "this PC") opens neo://connect?server=<this origin>, which points the installed app at
 * this Neo (the app asks "Connect Neo to <host>?" first).
 *
 * Until Apple approves the developer account the Mac build is ad-hoc signed,
 * so macOS blocks the first open. The steps for that come from the server's
 * build info (mac_gatekeeper_steps) and disappear by themselves once a build
 * is notarized.
 */

export type DesktopAvailability = {
  mac?: boolean
  win?: boolean
  win_installer?: string | null
  version?: string | null
  mac_zip_arm64?: string | null
  mac_zip_x64?: string | null
  mac_gatekeeper_steps?: boolean
}

export type MacArch = 'arm64' | 'x64'

/** Which Mac build to put on the big button. Browsers do not say outright:
 *  Chromium reports the CPU through userAgentData, Safari only through the
 *  GPU name. Anything unknown is Apple Silicon, which every Mac sold since
 *  2021 is (and the Intel link stays visible right under it). */
export function pickMacArch(hints: { uaArch?: string | null; gpu?: string | null }): MacArch {
  const arch = (hints.uaArch || '').toLowerCase()
  if (arch.startsWith('x86')) return 'x64'
  if (arch.startsWith('arm')) return 'arm64'
  const gpu = (hints.gpu || '').toLowerCase()
  if (/\bintel\b|\bamd\b|radeon/.test(gpu) && !/apple/.test(gpu)) return 'x64'
  return 'arm64'
}

export function hasDesktopDownloads(a: DesktopAvailability | null): boolean {
  return !!a && !!(a.mac_zip_arm64 || a.mac_zip_x64 || a.win_installer || a.mac)
}

export function macScriptCommand(origin: string): string {
  return `curl -fsSL ${origin}/static/desktop/install.sh | bash`
}

export function connectUrl(origin: string): string {
  return `neo://connect?server=${encodeURIComponent(origin)}`
}

export const desktopFileUrl = (name: string) => `/static/desktop/${encodeURIComponent(name)}`

export async function fetchAvailability(): Promise<DesktopAvailability> {
  try {
    const r = await fetch('/static/desktop/available.json', { cache: 'no-store' })
    if (!r.ok) return {}
    return (await r.json()) as DesktopAvailability
  } catch {
    return {}
  }
}

export async function detectMacArch(): Promise<MacArch> {
  let uaArch: string | null = null
  let gpu: string | null = null
  try {
    const uad = (navigator as { userAgentData?: { getHighEntropyValues?: (h: string[]) => Promise<{ architecture?: string }> } }).userAgentData
    if (uad?.getHighEntropyValues) uaArch = (await uad.getHighEntropyValues(['architecture'])).architecture || null
  } catch { /* not offered */ }
  if (!uaArch) {
    try {
      const gl = document.createElement('canvas').getContext('webgl')
      const ext = gl?.getExtension('WEBGL_debug_renderer_info')
      if (gl && ext) gpu = String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) || '')
    } catch { /* no webgl */ }
  }
  return pickMacArch({ uaArch, gpu })
}

const MAC_LABEL: Record<MacArch, string> = { arm64: 'Apple Silicon', x64: 'Intel' }

export function DesktopAppPane({ initial, arch: forcedArch, platform }: {
  /** Tests pass these; the live pane fetches and detects. */
  initial?: DesktopAvailability
  arch?: MacArch
  platform?: ClientPlatform
} = {}) {
  const [a, setA] = useState<DesktopAvailability | null>(initial ?? null)
  const [arch, setArch] = useState<MacArch>(forcedArch ?? 'arm64')

  useEffect(() => {
    if (initial) return
    let live = true
    fetchAvailability().then(v => { if (live) setA(v) })
    return () => { live = false }
  }, [initial])

  useEffect(() => {
    if (forcedArch) return
    let live = true
    detectMacArch().then(v => { if (live) setArch(v) })
    return () => { live = false }
  }, [forcedArch])

  const origin = typeof window !== 'undefined' ? window.location.origin : ''

  const hasWindows = !!(a?.win || a?.win_installer)

  return (
    <section className="mt-6 rounded-card border border-line bg-paper p-5" data-testid="desktop-app-pane">
      <h2 className="text-[15px] font-medium text-ink">{hasWindows ? 'Neo for Mac and Windows' : 'Neo for Mac'}</h2>
      {a === null ? (
        <p className="mt-3 text-[13px] text-ink-muted">Loading…</p>
      ) : !hasDesktopDownloads(a) ? (
        <p className="mt-1 text-[13px] text-ink-muted" data-testid="desktop-none">
          This Neo doesn't have the desktop app to download yet. Ask your Neo admin to
          update to a release that includes it.
        </p>
      ) : (
        <DesktopDownloads a={a} arch={arch} origin={origin} platform={platform ?? detectPlatform()} />
      )}
    </section>
  )
}

function DesktopDownloads({ a, arch, origin, platform }: { a: DesktopAvailability; arch: MacArch; origin: string; platform: ClientPlatform }) {
  const hasWindows = !!(a.win || a.win_installer)
  const zips: Partial<Record<MacArch, string>> = {}
  if (a.mac_zip_arm64) zips.arm64 = a.mac_zip_arm64
  if (a.mac_zip_x64) zips.x64 = a.mac_zip_x64
  // The big button is the detected Mac when this server has that build.
  const primary: MacArch | null = zips[arch] ? arch : (zips.arm64 ? 'arm64' : zips.x64 ? 'x64' : null)
  const others = (Object.keys(zips) as MacArch[]).filter(k => k !== primary)
  const steps = a.mac_gatekeeper_steps !== false
  const isMac = platform === 'mac'
  // A phone, tablet or Linux machine can't run the desktop app, so it is never
  // called "this Mac" and gets no Connect button of its own.
  const canRunHere = hasNativeApp(platform)
  // The big button is for the computer you are on.
  const winFirst = platform === 'windows' && !!a.win_installer
  const secondary = 'inline-flex items-center gap-1 rounded-pill border border-line px-3 py-1.5 text-[12.5px] text-ink hover:border-ink-muted'

  return (
    <>
      <p className="mt-1 text-[13px] text-ink-muted">
        The desktop app keeps Neo in its own window and lets Neo use {canRunHere ? 'this' : 'your'} computer's
        browser for sign-ins.{a.version ? ` Version ${a.version}.` : ''}
      </p>

      <div className="mt-4 flex flex-wrap items-center gap-2">
        {winFirst && (
          <AccentButton href={desktopFileUrl(a.win_installer!)} data-testid="win-download">
            <WindowsLogo size={14} weight="fill" className="-mt-0.5 mr-1 inline" />
            Download Neo for Windows
          </AccentButton>
        )}
        {winFirst && primary && (
          <a href={desktopFileUrl(zips[primary]!)} data-testid="mac-primary" className={secondary}>
            <AppleLogo size={14} weight="fill" /> Download for Mac
          </a>
        )}
        {!winFirst && primary && (
          <AccentButton href={desktopFileUrl(zips[primary]!)} data-testid="mac-primary">
            <AppleLogo size={14} weight="fill" className="-mt-0.5 mr-1 inline" />
            Download Neo for Mac
          </AccentButton>
        )}
        {!winFirst && a.win_installer && (
          <a href={desktopFileUrl(a.win_installer)} data-testid="win-download" className={secondary}>
            <WindowsLogo size={14} weight="fill" /> Download for Windows
          </a>
        )}
      </div>
      {winFirst && (
        <p className="mt-2 text-[13px] text-ink" data-testid="win-steps">
          Open the downloaded file and follow the installer.
        </p>
      )}
      {primary && (
        <p className="mt-2 text-[12px] text-ink-muted" data-testid="mac-links">
          For a Mac with {MAC_LABEL[primary]}:{' '}
          <a className="underline" href={desktopFileUrl(zips[primary]!)}>{zips[primary]}</a>
          {others.map(o => (
            <span key={o}>
              {' · '}Mac with {MAC_LABEL[o]}:{' '}
              <a className="underline" href={desktopFileUrl(zips[o]!)}>{zips[o]}</a>
            </span>
          ))}
          <span className="block">Not sure which Mac you have? Apple menu → About This Mac → "Chip" says Apple or Intel.</span>
        </p>
      )}

      {primary && (
        <>
          <h3 className="mt-5 text-[13.5px] font-medium text-ink">Install on a Mac</h3>
          <ol className="mt-2 list-decimal space-y-1 pl-5 text-[13px] text-ink" data-testid="mac-steps">
            <li>Open the downloaded file in your Downloads folder. It unzips into <b>Neo</b>.</li>
            <li>Drag <b>Neo</b> into your <b>Applications</b> folder.</li>
            <li>Open Neo from Applications.</li>
          </ol>

          {steps && (
            <div className="mt-4 rounded-card bg-bubble p-3" data-testid="gatekeeper-steps">
              <p className="text-[13px] text-ink">
                The first time, your Mac says it can't check Neo for malicious software
                and won't open it. That's expected for now: Apple hasn't finished
                approving our developer account. To open it anyway:
              </p>
              <p className="mt-3 text-[12.5px] font-medium text-ink">macOS 15 Sequoia or newer</p>
              <ol className="mt-1 list-decimal space-y-1 pl-5 text-[13px] text-ink">
                <li>Click <b>Done</b> on the warning.</li>
                <li>Open the Apple menu → <b>System Settings</b> → <b>Privacy &amp; Security</b>.</li>
                <li>Scroll down to <b>Security</b>. Next to "Neo was blocked", click <b>Open Anyway</b>.</li>
                <li>Enter your Mac password, then click <b>Open Anyway</b> once more.</li>
              </ol>
              <p className="mt-3 text-[12.5px] font-medium text-ink">macOS 14 Sonoma or older</p>
              <ol className="mt-1 list-decimal space-y-1 pl-5 text-[13px] text-ink">
                <li>Click <b>OK</b> on the warning.</li>
                <li>In Applications, hold <b>Control</b> and click Neo, then choose <b>Open</b>.</li>
                <li>Click <b>Open</b> in the box that appears. (If there's no Open button, use the System Settings steps above.)</li>
              </ol>
              <p className="mt-2 text-[12px] text-ink-muted">You only do this once. After that Neo opens like any other app.</p>
            </div>
          )}
        </>
      )}

      {!primary && a.mac && (
        // No one-click Mac build on this server yet, but the install script
        // and its archives are here (Mac users reaching this pane
        // from a connect card saw only the Windows download and a dead end).
        <>
          <h3 className="mt-5 text-[13.5px] font-medium text-ink">Install on a Mac</h3>
          <ol className="mt-2 list-decimal space-y-1 pl-5 text-[13px] text-ink" data-testid="mac-script-steps">
            <li>Open <b>Terminal</b> (Applications → Utilities).</li>
            <li>Paste this line and press Return. It installs Neo into Applications.</li>
          </ol>
          <pre className="mt-2 overflow-x-auto rounded-card bg-bubble p-2 text-[12px] text-ink" data-testid="mac-script">
            {macScriptCommand(origin)}
          </pre>
        </>
      )}

      <h3 className="mt-5 text-[13.5px] font-medium text-ink">Connect the app to this Neo</h3>
      {canRunHere ? (
        <>
          <p className="mt-1 text-[13px] text-ink-muted">
            Once Neo is installed, click below{!isMac ? ' (it works on a Mac too)' : hasWindows ? ' (it works on Windows too)' : ''}. Your computer asks to
            open Neo, then Neo asks to connect to {origin ? new URL(origin).host : 'this Neo'}.
          </p>
          <div className="mt-2">
            <a href={connectUrl(origin)} data-testid="connect-mac" className={secondary}>
              <Plugs size={14} weight="bold" /> {isMac ? 'Connect this Mac' : 'Connect this PC'}
            </a>
          </div>
        </>
      ) : (
        <p className="mt-1 text-[13px] text-ink-muted" data-testid="connect-elsewhere">
          The app runs on {hasWindows ? 'Mac and Windows computers' : 'Mac computers. Windows is coming soon'}. Once Neo is installed on one, open this page
          in that computer's browser to connect it to {origin ? new URL(origin).host : 'this Neo'}.
        </p>
      )}

      {/* The app looks for older copies on a Mac only. */}
      {isMac && (
        <p className="mt-5 text-[12px] text-ink-muted" data-testid="old-echo-note">
          If an older Neo or Neo app is on this Mac, Neo will offer to remove it the first time it opens.
        </p>
      )}
    </>
  )
}

/* ── Settings → Devices: "Get Neo on a device" ─────────────────────────────
 * Avery: "How am I supposed to download the Mac client? ... there
 * should be download links for all device types on the Devices page." Every
 * platform Neo runs on gets one row with the one action that installs it; the
 * row for the device you're on is marked "This device" and sorted first. */

export type DownloadRow = {
  key: 'mac_arm64' | 'mac_x64' | 'windows' | 'ios' | 'android'
  title: string
  detail: string
  href?: string          // a direct download from THIS server
  thisDevice: boolean
}

export function deviceDownloadRows(
  a: DesktopAvailability | null,
  platform: ClientPlatform,
  arch: MacArch,
): DownloadRow[] {
  const rows: DownloadRow[] = []
  const v = a?.version ? ` Version ${a.version}.` : ''
  if (a?.mac_zip_arm64) rows.push({ key: 'mac_arm64', title: 'Mac with Apple Silicon (M1 or newer)',
    detail: `Open the download, drag Neo into Applications, then open it.${v}`,
    href: desktopFileUrl(a.mac_zip_arm64), thisDevice: platform === 'mac' && arch === 'arm64' })
  if (a?.mac_zip_x64) rows.push({ key: 'mac_x64', title: 'Mac with Intel',
    detail: `Open the download, drag Neo into Applications, then open it.${v}`,
    href: desktopFileUrl(a.mac_zip_x64), thisDevice: platform === 'mac' && arch === 'x64' })
  if (a?.win_installer) rows.push({ key: 'windows', title: 'Windows PC',
    detail: 'Run the installer. It updates itself to the latest Neo after the first launch.',
    href: desktopFileUrl(a.win_installer), thisDevice: platform === 'windows' })
  rows.push({ key: 'ios', title: 'iPhone or iPad',
    detail: isNativeShell() ? "You're in the Neo app on this device. Nothing to install."
      : 'Get the Neo app, or open this Neo in Safari, tap Share, then Add to Home Screen.',
    thisDevice: platform === 'ios' })
  rows.push({ key: 'android', title: 'Android',
    detail: 'Open this Neo in Chrome, tap the ⋮ menu, then Install app.',
    thisDevice: platform === 'android' })
  // A Mac whose chip we couldn't tell still gets a marked row.
  if (platform === 'mac' && !rows.some(r => r.thisDevice)) {
    const m = rows.find(r => r.key.startsWith('mac'))
    if (m) m.thisDevice = true
  }
  return [...rows.filter(r => r.thisDevice), ...rows.filter(r => !r.thisDevice)]
}

/** The empty device list. It names the download only when there is one. */
export function NoDevicesYet() {
  const [a, setA] = useState<DesktopAvailability | null>(null)
  useEffect(() => {
    let live = true
    fetchAvailability().then(v => { if (live) setA(v) })
    return () => { live = false }
  }, [])
  return (
    <p className="mt-3 text-[13px] text-ink-muted">
      No devices paired yet.
      {deviceDownloadRows(a, 'other', 'arm64').some(r => r.href)
        && ' Download the desktop app above and open it; it pairs itself automatically.'}
    </p>
  )
}

export function DeviceDownloads({ initial, platform: forcedPlatform, arch: forcedArch }: {
  initial?: DesktopAvailability
  platform?: ClientPlatform
  arch?: MacArch
} = {}) {
  const [a, setA] = useState<DesktopAvailability | null>(initial ?? null)
  const [arch, setArch] = useState<MacArch>(forcedArch ?? 'arm64')
  const platform = forcedPlatform ?? detectPlatform()

  useEffect(() => {
    if (initial) return
    let live = true
    fetchAvailability().then(v => { if (live) setA(v) })
    return () => { live = false }
  }, [initial])
  useEffect(() => {
    if (forcedArch || platform !== 'mac') return
    let live = true
    detectMacArch().then(v => { if (live) setArch(v) })
    return () => { live = false }
  }, [forcedArch, platform])

  const origin = typeof window !== 'undefined' ? window.location.origin : ''
  const rows = deviceDownloadRows(a, platform, arch)
  const hasDesktop = rows.some(r => r.href)

  return (
    <section className="mt-6 rounded-card border border-line bg-paper p-5" data-testid="device-downloads">
      <h2 className="text-[15px] font-medium text-ink">Get Neo on a device</h2>
      <p className="mt-1 text-[13px] text-ink-muted">
        The desktop app lets Neo use a computer's browser and Messages for you. On a phone or
        tablet, add {origin ? new URL(origin).host : 'this Neo'} to your Home Screen.
      </p>
      {a !== null && !hasDesktop && (
        <p className="mt-2 text-[12.5px] text-ink-muted" data-testid="desktop-none">
          This Neo doesn't have the desktop app to download yet.
        </p>
      )}
      <ul className="mt-3 divide-y divide-line">
        {rows.map(r => (
          <li key={r.key} className="flex items-start justify-between gap-3 py-3" data-testid={`dl-${r.key}`}>
            <div className="min-w-0">
              <p className="flex items-center gap-2 text-[13.5px] font-medium text-ink">
                {r.key.startsWith('mac') || r.key === 'ios'
                  ? <AppleLogo size={14} weight="fill" />
                  : r.key === 'windows' ? <WindowsLogo size={14} weight="fill" /> : <AndroidLogo size={14} weight="fill" />}
                {r.title}
                {r.thisDevice && (
                  <span className="rounded-pill bg-blue-soft px-2 py-0.5 text-[11px] text-blue-deep" data-testid="this-device">
                    This device
                  </span>
                )}
              </p>
              <p className="mt-0.5 text-[12.5px] text-ink-muted">{r.detail}</p>
            </div>
            {r.href ? (
              r.thisDevice
                ? <AccentButton size="xs" href={r.href} data-testid={`dl-${r.key}-btn`}>Download</AccentButton>
                : <a href={r.href} data-testid={`dl-${r.key}-btn`}
                    className="shrink-0 rounded-pill border border-line px-3 py-1 text-[12.5px] text-ink hover:border-ink-muted">Download</a>
            ) : null}
          </li>
        ))}
      </ul>
      {hasDesktop && (
        <p className="mt-2 text-[12px] text-ink-muted">
          First time on a Mac, macOS may block Neo from opening.{' '}
          <Link className="underline" to="/settings/desktop">Step-by-step install help</Link>
        </p>
      )}
    </section>
  )
}
