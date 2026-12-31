import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom'
import { backLinkClick } from '../lib/goBack'
import clsx from 'clsx'
import { ArrowClockwise, ArrowSquareOut, CaretLeft, GearSix, PuzzlePiece, Sparkle } from '@phosphor-icons/react'
import { CopyLinkButton } from './AppSettingsPage'
import { askNeoAboutApp, listOrgApps, mintAppUrl, type OrgApp } from '../lib/api'
import { askFromAppMessage, prefillComposer } from '../lib/askNeo'
import { TaskPanel, TASK_PANEL_CLEARANCE } from '../components/TaskPanel'

import { assistantName } from '../lib/brand'
import { readPaint } from '../lib/paintCache'
import { useIconSrc } from '../lib/iconCache'
import { glassLogo, prettySlug } from '../lib/appLogo'
import { TopBar, TOP_BAR_LEAD_LINK } from '../components/TopBar'
/**
 * Opening an app.
 *
 * The frame here is a CROSS-ORIGIN iframe pointed at the app's own hostname
 * ({slug}.apps.…), not a same-origin embed. That is the entire security
 * story and the reason this page is so thin: the browser, not this
 * component, is what keeps an app's JavaScript away from Neo's session
 * cookie and its authenticated API. Nothing here should ever be "helpfully"
 * relaxed into a same-origin load or a srcdoc — see neo/web/routes/app_ui.py.
 *
 * The URL is minted per launch (POST …/ui/token) rather than stored, so the
 * capability is issued to the person clicking, at the moment they click, and
 * expires on its own. A stale tab that 404s is a re-open, not a stuck state.
 *
 * `allow-same-origin` IS set, and only reads as safe because the origin is
 * per-app: it lets an app use storage and fetch its own files, and the thing
 * it grants same-origin access TO is the app itself.
 */

type Phase =
  | { at: 'loading' }
  | { at: 'ready'; url: string; host?: string }
  | { at: 'error'; title: string; detail: string; retry: boolean }

function explain(error?: string, detail?: string): { title: string; detail: string } {
  if (error === 'apps_host_not_configured') {
    // Deliberately NOT the server's `detail`. That string names an
    // environment variable and an nginx file, which is the right answer for
    // whoever installs this and pure noise for everyone else who taps Open.
    // The operator instructions live in tools/nginx/neo-apps.conf.
    return {
      title: 'App hosting is not switched on yet',
      detail:
        'Apps run on their own web address so their code stays outside Neo. ' +
        'That address has not been set up on this deployment yet, so there is ' +
        'nothing to open. An admin can turn it on.',
    }
  }
  if (error === 'no_ui') {
    return {
      title: 'This app has no page yet',
      detail:
        'It runs, but it does not ship anything to open. Its owner can add one with an index.html.',
    }
  }
  return {
    title: "You can't open this app",
    detail: detail || 'It may have been unshared, or it may not exist.',
  }
}

/* DEEP LINKS INTO AN APP: /apps/<slug>#/finding/<id> is a link to
 * a place INSIDE the app, so the host's fragment is handed to the app's frame.
 * A fragment never reaches a server and cannot change the frame's origin, so
 * this widens nothing; it is capped so a pasted URL can't bloat the src. Only
 * the fragment moves: the minted URL's own path and token are kept as-is. */
export const MAX_APP_HASH = 512
export function withAppHash(url: string, hash: string): string {
  if (!hash || hash === '#' || hash.length > MAX_APP_HASH) return url
  try {
    const u = new URL(url)
    u.hash = hash
    return u.toString()
  } catch {
    return url
  }
}

export function AppPage() {
  const navigate = useNavigate()
  const { hash } = useLocation()
  const { slug = '' } = useParams<{ slug: string }>()
  const [phase, setPhase] = useState<Phase>({ at: 'loading' })
  // Seeded from the Apps grid's cached list, so the header shows the app's
  // real name and logo the instant it opens (Avery: "the app page
  // itself needs to show the logo") instead of "device_lab" + a puzzle piece
  // while the slow app list loads.
  const [app, setApp] = useState<OrgApp | null>(
    () => readPaint<OrgApp[]>('apps:neo')?.find(a => a.slug === slug) ?? null,
  )
  const [logoBroken, setLogoBroken] = useState(false)
  // Bumped to force the iframe to remount — an app is edited in place, so
  // "I just changed it, show me" has to be one tap and not a page reload.
  const [nonce, setNonce] = useState(0)
  const frameRef = useRef<HTMLIFrameElement | null>(null)

  // ASK NEO: a docked, non-modal thread about THIS app, for THIS
  // viewer. The server owns the binding, so the first open mints the thread
  // and every later open — here or from the app's Home card — reuses it.
  const [ask, setAsk] = useState<{ task: number; key: number } | null>(null)
  const [askBusy, setAskBusy] = useState(false)
  const [askError, setAskError] = useState<string | null>(null)
  const askBusyRef = useRef(false)
  const openAsk = useCallback(
    async (text?: string) => {
      if (askBusyRef.current) return
      askBusyRef.current = true
      setAskBusy(true)
      setAskError(null)
      try {
        const r = await askNeoAboutApp(slug)
        if (text) prefillComposer(r.task_number, text)
        // A new key remounts the thread so a prefilled question shows up even
        // when the panel was already open.
        setAsk(prev => ({ task: r.task_number, key: (prev?.key ?? 0) + (text ? 1 : 0) }))
      } catch (e) {
        setAskError((e as Error)?.message || "Couldn't open the Ask Neo thread.")
      } finally {
        askBusyRef.current = false
        setAskBusy(false)
      }
    },
    [slug],
  )
  const closeAsk = useCallback(() => setAsk(null), [])

  const launch = useCallback(() => {
    setPhase({ at: 'loading' })
    mintAppUrl(slug)
      .then(r => {
        if (r.url) {
          setPhase({ at: 'ready', url: r.url, host: r.host })
          setNonce(n => n + 1)
        } else {
          const { title, detail } = explain(r.error, r.detail)
          setPhase({ at: 'error', title, detail, retry: r.error !== 'no_ui' })
        }
      })
      .catch(() =>
        setPhase({
          at: 'error',
          title: "Couldn't reach Neo",
          detail: 'The launch request failed. Check your connection and try again.',
          retry: true,
        }),
      )
  }, [slug])

  useEffect(() => {
    if (slug) launch()
  }, [slug, launch])

  // The app may ask for the panel itself: postMessage({type:'neo:ask', text})
  // from ITS frame, on ITS origin (lib/askNeo validates both). The text is
  // prefilled, never sent — the person presses Send.
  const appUrl = phase.at === 'ready' ? phase.url : null
  useEffect(() => {
    if (!appUrl) return
    const onMessage = (ev: MessageEvent) => {
      const text = askFromAppMessage(ev, appUrl, frameRef.current?.contentWindow)
      if (text === null) return
      void openAsk(text)
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
  }, [appUrl, openAsk])

  // Only for the title — the app itself is served by the app host, so this
  // failing costs a nice name and nothing else.
  useEffect(() => {
    const ctrl = new AbortController()
    listOrgApps(ctrl.signal)
      .then(rows => { const hit = rows.find(a => a.slug === slug); if (hit) setApp(hit) })
      .catch(() => {})
    return () => ctrl.abort()
  }, [slug])

  const name = app?.display_name || prettySlug(slug)
  const logo = app?._icon_url && !logoBroken ? glassLogo(app._icon_url) : null
  const logoSrc = useIconSrc(logo)

  useEffect(() => {
    document.title = `${name} · ${assistantName()}`
  }, [name])

  return (
    <main className={clsx('flex min-h-app flex-col bg-canvas text-ink', ask && TASK_PANEL_CLEARANCE)}>
      <TopBar
        title={name}
        lead={
          <>
            <Link to="/apps" onClick={backLinkClick(navigate)} className={TOP_BAR_LEAD_LINK} aria-label="Back to Apps">
              <CaretLeft size={17} />
            </Link>
            {/* The app's mark rides with the title: desktop only, so the
                phone row keeps the same count of boxes as every other page. */}
            {logo ? (
              <span className="app-glass relative hidden size-8 shrink-0 overflow-hidden sm:block">
                <img src={logoSrc ?? logo} alt="" draggable={false} className="size-full rounded-[22%] object-cover"
                  onError={() => setLogoBroken(true)} />
              </span>
            ) : (
              <span className="hidden size-8 shrink-0 place-items-center rounded-xl bg-bubble text-ink-soft sm:grid">
                <PuzzlePiece size={17} weight="duotone" />
              </span>
            )}
          </>
        }
        actions={
          <>
            <button
              type="button"
              onClick={() => (ask ? closeAsk() : void openAsk())}
              disabled={askBusy}
              aria-pressed={!!ask}
              aria-label={ask ? 'Close Ask Neo' : `Ask Neo about ${name}`}
              title={askError || (ask ? 'Close Ask Neo' : 'Ask Neo about this app')}
              className={clsx(
                'flex h-8 shrink-0 items-center gap-1.5 rounded-pill px-3 text-[13px] font-medium transition-colors',
                ask ? 'bg-blue-soft text-blue-deep' : 'bg-bubble text-ink-soft hover:text-ink',
                askError && 'text-red-600',
                askBusy && 'opacity-60',
              )}
            >
              <Sparkle size={14} weight="fill" />
              <span className="hidden sm:inline">Ask Neo</span>
            </button>
            <button
              type="button"
              onClick={launch}
              className={TOP_BAR_LEAD_LINK}
              aria-label="Reload this app"
              title="Reload"
            >
              <ArrowClockwise size={16} />
            </button>
            {phase.at === 'ready' && (
              <a
                href={withAppHash(phase.url, hash)}
                target="_blank"
                // The app host is another origin: without noopener it would get
                // a window handle back into Neo's tab.
                rel="noopener noreferrer"
                className={clsx(TOP_BAR_LEAD_LINK, 'hidden sm:grid')}
                aria-label={`Open ${name} in a new tab`}
                title="Open in a new tab"
              >
                <ArrowSquareOut size={16} />
              </a>
            )}
            <span className="hidden sm:contents">
              <CopyLinkButton slug={slug} compact />
            </span>
            <Link
              to={`/apps/${encodeURIComponent(slug)}/settings`}
              className={TOP_BAR_LEAD_LINK}
              aria-label={`Settings for ${name}`}
              title="App settings"
            >
              <GearSix size={16} />
            </Link>
          </>
        }
      />

      {phase.at === 'loading' && (
        <div className="mx-auto flex max-w-[64rem] flex-col items-center gap-4 px-4 py-16 text-center sm:px-8">
          {logo && (
            <span className="app-glass relative block size-20 overflow-hidden">
              <img src={logo} alt="" draggable={false} className="size-full rounded-[22%] object-cover"
                onError={() => setLogoBroken(true)} />
            </span>
          )}
          <p className="text-[13px] text-ink-muted">Opening {name}…</p>
        </div>
      )}

      {phase.at === 'error' && (
        <div className="mx-auto max-w-[36rem] px-4 py-16 text-center sm:px-8">
          <p className="text-[15px] font-medium text-ink">{phase.title}</p>
          <p className="mt-2 text-[13px] leading-relaxed text-ink-muted">{phase.detail}</p>
          <div className="mt-5 flex items-center justify-center gap-2">
            {phase.retry && (
              <button
                type="button"
                onClick={launch}
                className="rounded-xl bg-ink px-3 py-1.5 text-[13px] font-medium text-canvas"
              >
                Try again
              </button>
            )}
            <Link
              to="/apps"
              className="rounded-xl border border-line px-3 py-1.5 text-[13px] font-medium text-ink-soft"
            >
              Back to apps
            </Link>
          </div>
        </div>
      )}

      {phase.at === 'ready' && (
        <iframe
          // Namespaced, never a bare number: the iframe and the Ask panel are
          // SIBLINGS under <main>, and when both keys were plain counters they
          // collided at 1 (first launch, first prefilled ask). React's keyed
          // reconcile then lost the iframe fiber, appended a second copy of
          // the app and never removed the first (phone: two
          // stacked apps after closing the Ask sheet), and reloaded the app
          // on every open and close. AppPage.askNeo.test.tsx pins this.
          key={`frame-${nonce}`}
          src={withAppHash(phase.url, hash)}
          title={name}
          className="min-h-0 w-full flex-1 border-0 bg-surface"
          // No allow-top-navigation and no allow-popups-to-escape-sandbox:
          // an app may run and use its own storage, and may not steer the
          // tab it is embedded in.
          sandbox="allow-scripts allow-forms allow-same-origin allow-popups allow-downloads"
          referrerPolicy="no-referrer"
          ref={frameRef}
        />
      )}

      {ask && (
        <TaskPanel key={`ask-${ask.key}`} taskNumber={ask.task} title={`Ask Neo · ${name}`} onClose={closeAsk} />
      )}
    </main>
  )
}
