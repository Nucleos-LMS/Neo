import { useEffect, useState } from 'react'
import { ArrowClockwise } from '@phosphor-icons/react'

/**
 * "New version available" handling for a long-lived PWA window.
 *
 * The build stamps dist/version.json and compiles the SAME stamp into this
 * bundle as __NEO_BUILD_VERSION__. We poll the deployed stamp (~90s) and
 * compare it against our own. When they differ this window is running stale
 * code — which is how bugs that were already fixed keep getting re-reported.
 *
 * WHY NOT LEARN OUR VERSION BY FETCHING (the bug): this used to
 * remember the first successful fetch as "the version we booted with". If that
 * first fetch failed — offline for a moment, a blip at load — the next poll
 * adopted whatever was live as the baseline, and a window open across a deploy
 * could never tell it was stale. No toast, no refresh, forever. A bundle that
 * knows its own identity has no such race.
 *
 * SILENT vs PROMPTED ("if it does it silently and nothing
 * breaks, that's fine; if that's not the case, that's more the issue"):
 * a stale window self-refreshes when it becomes visible, but ONLY when a
 * reload cannot destroy anything — see `reloadWouldLoseWork`. Otherwise we
 * show the toast and let the human pick the moment. Reloading out from under
 * someone mid-credential-paste is exactly the "something breaks" case.
 */

const POLL_MS = 90_000

/** Input types that hold text worth losing. `password` is the one that
 *  mattered: the workspace-setup wizard and the chat SecretCard render OAuth
 *  client secrets and API keys as password fields, and the old check ignored
 *  them, so an auto-reload could wipe a half-pasted secret. */
const TEXTY_INPUT = [
  'input[type="text"]',
  'input[type="password"]',
  'input[type="search"]',
  'input[type="email"]',
  'input[type="url"]',
  'input[type="tel"]',
  'input[type="number"]',
  'input:not([type])',
  'textarea',
].join(', ')

/**
 * True when reloading now could destroy work in progress. Checked before an
 * AUTOMATIC reload only — a human tapping the toast always wins.
 *
 * Any component that owns fragile state can opt out of silent reloads by
 * rendering `data-reload-unsafe` on an element while that state is live.
 */
export function reloadWouldLoseWork(): boolean {
  for (const el of document.querySelectorAll<HTMLElement>(TEXTY_INPUT)) {
    const v = (el as HTMLInputElement | HTMLTextAreaElement).value
    if (typeof v === 'string' && v.trim()) return true
  }
  if (document.querySelector('[contenteditable="true"]')) return true
  if (document.querySelector('[data-reload-unsafe]')) return true
  return false
}

async function fetchDeployedVersion(signal?: AbortSignal): Promise<string | null> {
  try {
    const res = await fetch('/app/version.json', { cache: 'no-store', signal })
    if (!res.ok) return null
    const d = (await res.json()) as { v?: unknown }
    return typeof d.v === 'string' ? d.v : null
  } catch {
    return null
  }
}

/** The version this bundle IS. Never fetched, so it cannot be raced. */
const MY_VERSION: string =
  typeof __NEO_BUILD_VERSION__ === 'string' ? __NEO_BUILD_VERSION__ : ''

export function UpdateToast() {
  const [stale, setStale] = useState(false)

  useEffect(() => {
    // No build stamp (dev server without the define) — nothing to compare.
    if (!MY_VERSION) return

    const ctrl = new AbortController()

    const check = async (): Promise<boolean> => {
      const deployed = await fetchDeployedVersion(ctrl.signal)
      if (deployed == null) return false // a failed poll is not evidence
      const isStale = deployed !== MY_VERSION
      if (isStale) setStale(true)
      return isStale
    }

    void check()
    const iv = window.setInterval(() => void check(), POLL_MS)

    // Coming back to the window: re-check NOW rather than up to 90s later,
    // and self-heal without a tap when a reload is safe.
    const onVisible = async () => {
      if (document.visibilityState !== 'visible') return
      if (await check() && !reloadWouldLoseWork()) window.location.reload()
    }
    const handler = () => void onVisible()
    document.addEventListener('visibilitychange', handler)

    return () => {
      window.clearInterval(iv)
      document.removeEventListener('visibilitychange', handler)
      ctrl.abort()
    }
  }, [])

  if (!stale) return null
  return (
    <div className="fixed inset-x-0 bottom-4 z-[90] flex justify-center px-4">
      <button
        type="button"
        onClick={() => window.location.reload()}
        className="glass-bar inline-flex items-center gap-2 rounded-pill border border-line px-4 py-2 text-[13px] font-medium text-ink shadow-soft transition-transform hover:scale-[1.02]"
      >
        <ArrowClockwise size={15} weight="bold" className="text-blue" />
        Neo was updated — tap to refresh
      </button>
    </div>
  )
}
