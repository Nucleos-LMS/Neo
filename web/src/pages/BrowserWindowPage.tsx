import { useEffect, useState } from 'react'
import { BrowserPane } from '../components/live/BrowserPane'
import { announcePanePopIn, type PaneWindowParams } from '../lib/browserPane'

/**
 * The browser pane popped out into its own window (/app/browser).
 * Avery: the right pane and the connect card's sign-in window are
 * ONE component. This page renders the very same BrowserPane, full-window,
 * reattaching to the same server session with takeover=1 — so the tab, its
 * page and anything typed into it come along. "Dock to side" hands it back to
 * the thread window (BroadcastChannel + opener) and closes this one.
 *
 * It replaces the legacy /browser-session/<platform> page for every SPA
 * entry point: the connect card and the pane's Pop out both land here.
 */
export function BrowserWindowPage({ params }: { params: PaneWindowParams | null }) {
  const [closed, setClosed] = useState(false)

  useEffect(() => {
    if (!params) return
    let host = params.platform
    try {
      if (params.url) host = new URL(params.url).hostname
    } catch {
      /* keep the platform name */
    }
    document.title = `${host} · Neo browser`
  }, [params])

  if (!params) {
    return (
      <main className="p-6 text-sm text-ink-muted">
        This browser link is incomplete. Open it again from the thread.
      </main>
    )
  }
  if (closed) {
    return (
      <main className="p-6 text-sm text-ink-muted">
        The browser is closed. You can close this window.
      </main>
    )
  }

  const shut = () => {
    window.close()
    // Browsers refuse window.close() on a window they didn't script open.
    setClosed(true)
  }

  return (
    <main className="flex h-[100dvh] flex-col bg-canvas p-3">
      <BrowserPane
        task={params.task}
        url={params.url}
        platform={params.platform}
        runtime={params.runtime}
        cs={params.cs}
        takeover
        standalone
        onClose={shut}
        onDock={
          params.task > 0
            ? cur => {
                announcePanePopIn({
                  task: params.task,
                  platform: params.platform,
                  url: cur || params.url,
                  cs: params.cs,
                  runtime: params.runtime,
                })
                shut()
              }
            : undefined
        }
      />
    </main>
  )
}
