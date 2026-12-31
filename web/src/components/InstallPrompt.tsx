import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { X, ShareNetwork, DownloadSimple } from '@phosphor-icons/react'
import { AccentButton } from './ui'
import { pickMacArch } from './DesktopApp'
import { detectPlatform, isStandaloneApp } from '../lib/platform'

/**
 * One-time install nudge (desktop-app aware).
 *
 *  - Inside the DESKTOP app (Electron): never shows — you're installed.
 *  - Mac/Windows offers appear only when this server can serve the app
 *    (/static/desktop/available.json); otherwise nothing native is pitched.
 *  - Desktop macOS browsers (Safari AND Chrome): when this server ships the
 *    signed .zip the card is a one-click download
 *    that leads to Settings → Desktop app for the first-open steps. The
 *    ad-hoc-signed zip opens after "Open Anyway"; the old unsigned build was
 *    auto-trashed as "malware" on Sequoia. A server with only the .tgz still
 *    gets the copy-paste Terminal command (curl | bash of install.sh).
 *  - iPhone/iPad: PWA instructions (Share → Add to Home Screen), never a
 *    desktop download. iPadOS Safari reports itself as "Macintosh", so the
 *    platform comes from lib/platform (touch points), not a UA regex
 *    (an iPad must never be offered the Mac app).
 *  - Android: Chromium's own Install button when it offers one.
 *  - Desktop Windows: a real download — Neo-Setup.exe, double-click, done
 *    (a self-packaged installer anyone can run). It is unsigned, so SmartScreen
 *    asks once; the card says so rather than letting it surprise anyone. The
 *    PowerShell one-liner still works and is what install.ps1 serves.
 *  - Linux Chromium: real PWA Install button (no native build).
 *  - Never shows when already running standalone. Dismissing is a SNOOZE,
 *    not forever: × hides it for a week, tapping Download for a day.
 *    It used to write a permanent '1' on either, so one download — or one ×
 *    months ago — meant the Mac never offered the app again, even after the
 *    app was gone. A legacy '1' counts as an expired snooze.
 *  - NEVER OVER THE COMPOSER (user sweep): on iPhone Safari the
 *    bottom card sat on the message box and the mic, so taps meant for them
 *    landed on the banner. While a composer is on the page the card docks to
 *    the TOP of the screen instead.
 */

/** True while a message composer is mounted on the page. */
export function composerOnPage(doc: Document = document): boolean {
  return !!doc.querySelector('[data-composer-row], #composer')
}

function useComposerOnPage(active: boolean): boolean {
  const [on, setOn] = useState(false)
  useEffect(() => {
    if (!active) return
    const check = () => setOn(composerOnPage())
    check()
    // Routes swap pages without reloading; follow the DOM while the card shows.
    const mo = new MutationObserver(check)
    mo.observe(document.body, { childList: true, subtree: true })
    return () => mo.disconnect()
  }, [active])
  return on
}

const KEY = 'echo-install-dismissed'
const DAY_MS = 24 * 60 * 60 * 1000
export const SNOOZE_DISMISS_MS = 7 * DAY_MS
export const SNOOZE_DOWNLOAD_MS = DAY_MS

/** The stored value is the time the snooze ENDS. Anything unparseable
 *  (null, the legacy permanent '1') is not snoozed. */
export function isSnoozed(stored: string | null, now = Date.now()): boolean {
  const until = Number(stored)
  return Number.isFinite(until) && until > now && stored !== '1'
}
// The installer is served by THIS server (it fills in its own origin), so the
// command names whatever host the app is running on — never a fixed one.
const MAC_INSTALL_CMD =
  `curl -fsSL ${typeof window !== 'undefined' ? window.location.origin : ''}/static/desktop/install.sh | bash`
// The PowerShell one-liner (irm …/install.ps1 | iex) still works and is what
// anyone scripting a rollout should use; the card offers the file instead.
// Which file (Neo-Setup.exe, or the pre-0.7.0 Echo-Setup.exe) comes from the
// server's availability report.

// What THIS server can actually serve: an instance
// without the desktop archives used to offer a command that 404'd halfway
// through. Unknown or unreachable = offer nothing native.
type DesktopAvailability = {
  mac?: boolean; win?: boolean; win_installer?: string | null
  mac_zip_arm64?: string | null; mac_zip_x64?: string | null
}

async function desktopAvailability(): Promise<DesktopAvailability> {
  try {
    const r = await fetch('/static/desktop/available.json', { cache: 'no-store' })
    if (!r.ok) return {}
    return (await r.json()) as DesktopAvailability
  } catch {
    return {}
  }
}

type BIPEvent = Event & { prompt: () => Promise<void> }

function isStandalone(): boolean {
  return isStandaloneApp()
}

export function InstallPrompt() {
  const [mode, setMode] = useState<'hidden' | 'ios' | 'desktop-mac' | 'desktop-win' | 'chromium'>('hidden')
  const [bip, setBip] = useState<BIPEvent | null>(null)
  const [copied, setCopied] = useState(false)
  const [winInstaller, setWinInstaller] = useState<string | null>(null)
  const [macZip, setMacZip] = useState<string | null>(null)
  const atTop = useComposerOnPage(mode !== 'hidden')

  useEffect(() => {
    // Never inside a ⌘L split pane iframe.
    if (new URLSearchParams(window.location.search).has('embed')) return
    const ua = navigator.userAgent
    // Inside the Neo desktop app there is nothing to install.
    if (/Electron/i.test(ua)) return
    try {
      // Installed as an app: nothing to offer (checked every load).
      if (isStandalone()) return
      if (isSnoozed(localStorage.getItem(KEY))) return
    } catch {
      return
    }
    const platform = detectPlatform({ ua, maxTouchPoints: navigator.maxTouchPoints })
    const ios = platform === 'ios'
    const mac = platform === 'mac'
    if (ios) {
      setMode('ios')
      return
    }
    let cancelled = false
    if (mac) {
      // Any desktop-mac browser: pitch the native app, not the PWA — when
      // this server has it.
      desktopAvailability().then((a) => {
        if (cancelled) return
        // Prefer the one-click zip (Apple Silicon unless the browser says
        // Intel); fall back to the install command.
        const arch = pickMacArch({ gpu: null })
        const zip = (arch === 'x64' ? a.mac_zip_x64 : a.mac_zip_arm64) || a.mac_zip_arm64 || a.mac_zip_x64
        if (zip) {
          setMacZip(`/static/desktop/${encodeURIComponent(zip)}`)
          setMode('desktop-mac')
        } else if (a.mac) {
          setMode('desktop-mac')
        }
      })
      return () => {
        cancelled = true
      }
    }
    if (platform === 'windows') {
      // Desktop Windows: pitch the native app, same as macOS. The card is a
      // file download, so it needs the .exe itself.
      desktopAvailability().then((a) => {
        if (cancelled || !a.win_installer) return
        setWinInstaller(`/static/desktop/${encodeURIComponent(a.win_installer)}`)
        setMode('desktop-win')
      })
      return () => {
        cancelled = true
      }
    }
    // Linux: PWA is still the best offer.
    const onBip = (e: Event) => {
      e.preventDefault()
      setBip(e as BIPEvent)
      setMode('chromium')
    }
    window.addEventListener('beforeinstallprompt', onBip)
    return () => window.removeEventListener('beforeinstallprompt', onBip)
  }, [])

  if (mode === 'hidden') return null

  const dismiss = (forMs: number = SNOOZE_DISMISS_MS) => {
    try {
      localStorage.setItem(KEY, String(Date.now() + forMs))
    } catch {
      /* private mode */
    }
    setMode('hidden')
  }

  return (
    <div
      data-testid="install-prompt"
      data-dock={atTop ? 'top' : 'bottom'}
      className={
        atTop
          ? 'fixed inset-x-0 top-0 z-40 px-4 pt-[max(env(safe-area-inset-top),0.75rem)]'
          : 'fixed inset-x-0 bottom-0 z-40 px-4 pb-[max(env(safe-area-inset-bottom),0.75rem)]'
      }
    >
      <div className="mx-auto flex max-w-[34rem] items-center gap-3 rounded-card border border-line bg-paper px-4 py-3 shadow-lift">
        <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-card bg-bubble">
          <DownloadSimple size={17} weight="bold" className="text-blue" />
        </span>
        <p className="min-w-0 flex-1 text-[13px] leading-snug text-ink">
          {mode === 'desktop-win' ? (
            <>
              Get the <b>Neo desktop app</b> — download the installer and run it.
              <span className="mt-0.5 block text-[11px] text-ink-muted">
                Windows will say the publisher is unknown: choose More info →
                Run anyway.
              </span>
            </>
          ) : mode === 'desktop-mac' && macZip ? (
            <>
              Get the <b>Neo desktop app</b> for Mac.
              <span className="mt-0.5 block text-[11px] text-ink-muted">
                The first open needs one extra step:{' '}
                <Link className="underline" to="/settings/desktop" onClick={() => setMode('hidden')}>see how</Link>
                {' '}(Intel Mac and Windows links are there too).
              </span>
            </>
          ) : mode === 'desktop-mac' ? (
            <>
              Get the <b>Neo desktop app</b> — paste this into Terminal to install:
              <code className="mt-1 block break-all rounded-card bg-bubble px-2 py-1 font-mono text-[11px] leading-relaxed text-ink">
                {MAC_INSTALL_CMD}
              </code>
            </>
          ) : mode === 'chromium' ? (
            <>Install Neo as an app — it gets its own window and works offline.</>
          ) : (
            <>
              Add Neo to your Home Screen: tap{' '}
              <ShareNetwork size={13} weight="bold" className="inline -mt-0.5" />{' '}
              <b>Share</b>, then <b>Add to Home Screen</b>, then <b>Add</b>.
              <span className="mt-0.5 block text-[11px] text-ink-muted">
                Then open Neo from the Home Screen icon. It runs full screen and can send you notifications.
              </span>
            </>
          )}
        </p>
        {mode === 'desktop-win' && winInstaller && (
          <AccentButton uppercase className="shrink-0" href={winInstaller}
            onClick={() => setTimeout(() => dismiss(SNOOZE_DOWNLOAD_MS), 1500)}>
            Download
          </AccentButton>
        )}
        {mode === 'desktop-mac' && macZip && (
          <AccentButton uppercase className="shrink-0" href={macZip}
            onClick={() => setTimeout(() => dismiss(SNOOZE_DOWNLOAD_MS), 1500)}>
            Download
          </AccentButton>
        )}
        {mode === 'desktop-mac' && !macZip && (
          <AccentButton uppercase className="shrink-0" onClick={() => {
              navigator.clipboard?.writeText(MAC_INSTALL_CMD).catch(() => {})
              setCopied(true)
              setTimeout(() => dismiss(SNOOZE_DOWNLOAD_MS), 1500)
            }}>
            {copied ? 'Copied' : 'Copy'}
          </AccentButton>
        )}
        {mode === 'chromium' && (
          <AccentButton uppercase className="shrink-0" onClick={() => {
              bip?.prompt().catch(() => {})
              dismiss()
            }}>
            Install
          </AccentButton>
        )}
        <button
          type="button"
          aria-label="Dismiss install prompt"
          onClick={() => dismiss()}
          className="shrink-0 rounded-pill p-1.5 text-ink-muted transition-colors hover:text-ink"
        >
          <X size={14} weight="bold" />
        </button>
      </div>
    </div>
  )
}
