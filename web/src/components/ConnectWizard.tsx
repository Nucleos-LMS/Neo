import { useCallback, useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { Link } from 'react-router-dom'
import { AccentButton } from './ui'
import {
  ArrowRight, CaretLeft, CheckCircle, Circle, CircleNotch, DeviceMobile, Desktop, Lock,
  PencilSimple, Question, ShieldCheck, Warning, X,
} from '@phosphor-icons/react'
import { accessView, sheetGate } from '../lib/connectSheet'
import { AppLogo } from './AppLogo'
import { AppSetupForm } from './AppSetupForm'
import {
  advanceConnect, cancelConnect, describeConnect, fallbackConnect,
  getDesktopStatus, getSetupStatus, pollConnect, requestConnectAccess,
  restoreShippedApp, rotateApiKey, startConnect, verifyConnect,
  type ConnectDescribe, type ConnectMethod, type ConnectSession,
  type DesktopDevice, type MethodType, type SetupSaveResult, type SetupStatus,
} from '../lib/api'

/**
 * Connect, as a wizard over a session — not an `<a href>`.
 *
 * The old Connect was a navigation: no state, so nothing could ever come back
 * to the user for a 2FA code, and a method that turned out to be blocked was
 * a dead end rather than a fork. Here the backend runs a ladder of methods and
 * a state machine (`/api/connect/*`), and this component renders whatever the
 * session currently says:
 *
 *   picking_method → gathering → launching
 *                  → needs_human(sign_in | 2fa | captcha | sso)
 *                  → verifying → connected | failed
 *
 * Two rules the mocks fixed in place:
 *
 *  1. ONE button. The user never picks between "Salesforce" and "Salesforce
 *     (browser session)" — that is an engineering decision on a consumer
 *     screen. Neo takes the strongest available method and falls back by
 *     itself. "Choose how" stays as a quiet link for whoever wants control.
 *  2. Neo hands back only when it genuinely must, and says WHY in words.
 *     needs_human is one component keyed off its reason, never three flows.
 */

type Step = 'intro' | 'methods' | 'runtime' | 'key' | 'live' | 'done' | 'blocked' | 'add_back' | 'setup' | 'setup_done'

const CHIP: Record<string, { label: string; cls: string }> = {
  connected: { label: 'Connected', cls: 'bg-green-soft text-green-deep' },
  expired: { label: 'Needs auth', cls: 'bg-orange-soft text-orange-deep' },
  available: { label: 'Using this', cls: 'bg-blue-soft text-blue-deep' },
  unavailable: { label: 'Needs admin', cls: 'bg-orange-soft text-orange-deep' },
}

/** needs_human copy. ONE component, the reason swaps the words. */
const HUMAN: Record<string, { title: string; body: (app: string) => string }> = {
  sign_in: {
    title: 'Sign in',
    body: a => `Sign in to ${a} the way you normally would.`,
  },
  '2fa': {
    // "Enter it HERE" was wrong and it mattered: the code goes in the sign-in
    // window Neo opened, not in this panel. Keep the copy neutral about
    // where — the same sentence is narrated inside that window too.
    title: 'Neo needs a code from you',
    body: a => `${a} is asking for a verification code. Enter it and Neo picks the sign-in back up.`,
  },
  captcha: {
    title: 'One human check',
    body: a => `${a} wants to know you're a person. Tap through it and Neo carries on.`,
  },
  sso: {
    title: 'Finishing with your identity provider',
    body: a => `${a} handed you to your company sign-in. Finish there and this comes back by itself.`,
  },
}

/** The first screen for this app and this person. */
function openOn(d: ConnectDescribe, orgSetup: boolean): Step {
  const gate = sheetGate(d)
  if (gate === 'add_back') return 'add_back'
  if (gate === 'set_up' || (orgSetup && d.org_setup?.can_manage)) return 'setup'
  // An org whose admin has not set the provider up stays on the first screen,
  // which then says so and offers "Ask my admin".
  return gate === 'blocked' ? 'blocked' : 'intro'
}

const names = (all: string[]) =>
  all.length < 2 ? all.join('') : `${all.slice(0, -1).join(', ')} or ${all[all.length - 1]}`

/** Only people Neo really told are named as asked. */
const askedLine = (asked: string[], canSetUp: string) => asked.length
  ? `Asked ${asked.join(', ')}.`
  : `Neo could not tell anyone just now. Ask ${canSetUp || 'whoever runs this Neo'} yourself.`

function MethodRow({ m, active }: { m: ConnectMethod; active: boolean }) {
  const chip = CHIP[m.status] ?? CHIP.unavailable
  const dim = m.status === 'unavailable'
  return (
    <li className={clsx('flex items-start gap-3 px-3.5 py-3', dim && 'opacity-60')}>
      <span className="mt-0.5 shrink-0">
        {m.status === 'connected' ? (
          <CheckCircle size={16} weight="fill" className="text-green" />
        ) : active ? (
          <ArrowRight size={16} weight="bold" className="text-blue" />
        ) : (
          <Circle size={16} className="text-ink-muted" />
        )}
      </span>
      <span className="min-w-0 flex-1">
        <span className="block text-[14px] font-medium leading-tight text-ink">{m.label}</span>
        <span className="mt-0.5 block text-[12px] leading-snug text-ink-muted">
          {m.status === 'unavailable' ? m.reason || m.detail : m.detail}
        </span>
      </span>
      <span className={clsx('shrink-0 rounded-pill px-2 py-0.5 text-2xs font-medium',
        active && m.status === 'available' ? CHIP.available.cls : chip.cls)}>
        {active && m.status === 'available' ? 'Using this' : chip.label}
      </span>
    </li>
  )
}

export function ConnectWizard({ appId, onClose, onConnected, onBack, orgSetup = false }: {
  appId: string
  /** Open on the org's own setup (an admin replacing a key). */
  orgSetup?: boolean
  onClose: () => void
  onConnected?: () => void
  /** Set by ConnectSheet: the header's left button goes back to the app
   *  picker (on the first screen) instead of closing. */
  onBack?: () => void
}) {
  const [desc, setDesc] = useState<ConnectDescribe | null>(null)
  const [sess, setSess] = useState<ConnectSession | null>(null)
  const [uiStep, setStep] = useState<Step>('intro')
  // THE SESSION STATE IS THE ONLY THING THAT ENDS THIS WIZARD, and it is
  // DERIVED, not synced.
  //
  // Each path used to decide for itself — the postMessage handler, the poll,
  // the manual check, the key save — and whichever path didn't think to look
  // left the user staring at a spinner over a connection that had already
  // landed. That is exactly what a session returning `connected` straight
  // from `advance` (a method already live, a resumed attempt) did: `launch`
  // put the wizard on the live screen, the poll refused to run because the
  // session was terminal, and nothing ever said otherwise. Computing the
  // screen from the session cannot have that gap, and unlike an effect that
  // copies state into state, it is right on the FIRST render rather than the
  // second.
  const step: Step =
    sess?.state === 'connected' ? 'done'
      : sess?.state === 'failed' ? 'blocked'
        : uiStep
  const [devices, setDevices] = useState<DesktopDevice[]>([])
  const [runtime, setRuntime] = useState('auto')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [asked, setAsked] = useState<string[] | null>(null)
  // The pasted key lives here for exactly as long as it takes to POST it to
  // the existing rotate-key endpoint, which validates it against the vendor
  // and writes it. Neo never echoes it back and never logs it.
  const [apiKey, setApiKey] = useState('')
  // null = not typed yet, so the saved address shows.
  const [typedAddress, setTypedAddress] = useState<string | null>(null)
  const [popupBlocked, setPopupBlocked] = useState(false)
  const [setup, setSetup] = useState<SetupStatus | null>(null)
  const [saved, setSaved] = useState<SetupSaveResult | null>(null)
  const sidRef = useRef<string | null>(null)
  // The OAuth round-trip runs in a POPUP, not this window. Navigating the
  // whole page away to the provider is what made OAuth the one method that
  // could never come back: the wizard, its session id and the verify step all
  // died at `location.assign`, so a user returned to a bare page and had to
  // work out for themselves whether it had worked. Every OAuth callback Neo
  // ships already posts `echo-connect-done` to `window.opener` — this is the
  // opener that was missing.
  const popupRef = useRef<Window | null>(null)
  const onChanged = useRef(onConnected)
  useEffect(() => { onChanged.current = onConnected }, [onConnected])

  useEffect(() => {
    let live = true
    const ac = new AbortController()
    describeConnect(appId, ac.signal)
      .then(d => {
        if (!live) return
        setDesc(d)
        setStep(openOn(d, orgSetup))
      })
      .catch(e => { if (live) setError(String(e?.message || e)) })
    getDesktopStatus(ac.signal)
      .then(r => { if (live) setDevices((r.devices || []).filter(d => d.online)) })
      .catch(() => { /* no paired device is the common case */ })
    return () => { live = false; ac.abort() }
  }, [appId, orgSetup])

  // The setup form's steps and fields. The server answers a super admin only.
  const wantsSetup = step === 'setup' && !setup && !desc?.org_setup?.settings
  useEffect(() => {
    if (!wantsSetup) return
    const ac = new AbortController()
    getSetupStatus(ac.signal).then(setSetup)
      .catch(e => { if (!ac.signal.aborted) setError(String(e?.message || e)) })
    return () => ac.abort()
  }, [wantsSetup])

  const removedSlug = desc?.org_setup?.slug
  const addBack = useCallback(async () => {
    if (!removedSlug) return
    setBusy(true); setError(null)
    try {
      await restoreShippedApp(removedSlug)
      const d = await describeConnect(appId)
      setDesc(d); setSetup(null); setStep(openOn(d, false))
      onChanged.current?.()
    } catch (e: unknown) {
      setError(String((e as Error)?.message || e))
    } finally { setBusy(false) }
  }, [appId, removedSlug])

  const setupSaved = useCallback(async (r: SetupSaveResult) => {
    setSaved(r); setSetup(null); setStep('setup_done')
    onChanged.current?.()
    // What each person can do now; the saved screen stands without it.
    try { setDesc(await describeConnect(appId)) } catch { /* shown on reopen */ }
  }, [appId])

  // Tell the page ONCE, when the connection actually lands — and close the
  // sign-in window, because leaving it open is how a person signs in twice.
  // Side effects only: the screen itself is DERIVED above, not synced here.
  const told = useRef(false)
  useEffect(() => {
    if (step !== 'done') return
    try { popupRef.current?.close() } catch { /* already gone */ }
    popupRef.current = null
    if (!told.current) { told.current = true; onConnected?.() }
  }, [step, onConnected])

  // The popup's callback page says it landed. Trust it enough to LOOK, never
  // enough to report success: a provider that redirected is not a token that
  // persisted, so this still runs the same verify probe every other method
  // ends with.
  useEffect(() => {
    function onDone(e: MessageEvent) {
      if (e.origin !== window.location.origin) return
      if ((e.data as { type?: string })?.type !== 'echo-connect-done') return
      try { popupRef.current?.close() } catch { /* already gone */ }
      popupRef.current = null
      const sid = sidRef.current
      if (!sid) return
      setBusy(true)
      verifyConnect(sid)
        .then(s => {
          setSess(s)
          if (s.state !== 'connected') {
            setError(s.message || 'Neo could not confirm the connection.')
          }
        })
        .catch(() => setError('Neo could not confirm the connection.'))
        .finally(() => setBusy(false))
    }
    window.addEventListener('message', onDone)
    return () => window.removeEventListener('message', onDone)
  }, [])

  // Poll the session while a browser stream is driving it. The session is the
  // only thing that knows a 2FA prompt appeared — the iframe can't tell us.
  useEffect(() => {
    const sid = sess?.session_id
    if (!sid || step !== 'live' || sess?.terminal) return
    const t = window.setInterval(() => {
      pollConnect(sid)
        .then(setSess)
        .catch(() => { /* a reaped session just stops updating */ })
    }, 1500)
    return () => window.clearInterval(t)
  }, [sess?.session_id, sess?.terminal, step])

  /** Open (or re-open) the sign-in window. ONE helper for both the OAuth
   *  hand-off and the streamed browser: they differ only in the URL, and a
   *  window the user accidentally closed is the same problem either way. */
  const openStream = useCallback((url: string): Window | null => {
    const w = window.open(url, 'echo-connect',
      'width=620,height=800,menubar=no,toolbar=no')
    setPopupBlocked(!w)
    if (w) popupRef.current = w
    return w
  }, [])

  const launch = useCallback(async (sid: string, rt?: string) => {
    setBusy(true)
    try {
      const s = await advanceConnect(sid, rt ?? runtime)
      setSess(s)
      if (s.redirect_url) {
        const w = openStream(s.redirect_url)
        // Popup blocked is the ONE case worth the old behaviour: a full
        // navigation still completes the connection, it just can't report
        // back. Better than a button that silently does nothing.
        if (!w) { window.location.assign(s.redirect_url); return }
        setStep('live')
        return
      }
      // An api_key method has nothing to stream and nowhere to send you —
      // the "window" is a text field. Same wizard, same ladder, same
      // verify step; only this screen differs.
      if (s.state === 'gathering') { setStep('key'); return }
      setStep('live')
      // THE STREAMED SIGN-IN IS A POPUP TOO, for a blunter reason than
      // OAuth: Neo serves every page under `frame-ancestors 'none'`
      // (nginx + CSPMiddleware), so an <iframe src="/browser-session/...">
      // in this modal is a guaranteed blank box. A popup also lets the
      // browser offer saved credentials, which is the whole advantage of
      // signing in the normal way. The wizard keeps narrating either way:
      // the SESSION is what knows a 2FA prompt appeared, and we poll it.
      if (s.stream_url) openStream(s.stream_url)
    } catch (e: unknown) {
      setError(String((e as Error)?.message || e))
    } finally { setBusy(false) }
  }, [runtime, openStream])

  const begin = useCallback(async (method?: MethodType) => {
    setBusy(true); setError(null)
    try {
      const s = await startConnect(appId, { method, runtime })
      sidRef.current = s.session_id
      setSess(s)
      if (s.state === 'failed') { setStep('blocked'); return }
      // Screen 4 is shown ONLY when there is a real choice to make: a paired
      // device, and a method that actually runs a browser.
      if (s.method?.type === 'browser' && devices.length > 0) { setStep('runtime'); return }
      await launch(s.session_id)
    } catch (e: unknown) {
      setError(String((e as Error)?.message || e))
    } finally { setBusy(false) }
  }, [appId, devices.length, runtime, launch])

  const check = useCallback(async () => {
    const sid = sess?.session_id
    if (!sid) return
    setBusy(true); setError(null)
    try {
      setSess(await verifyConnect(sid))
    } catch (e: unknown) {
      // Never swallow: with no catch, a failed check was an
      // unhandled rejection and the button just stopped saying "Checking…".
      setError(String((e as Error)?.message || e) || 'Neo could not check the sign-in.')
    } finally { setBusy(false) }
  }, [sess?.session_id])

  const tryNext = useCallback(async () => {
    const sid = sess?.session_id
    if (!sid) return
    setBusy(true)
    try {
      const s = await fallbackConnect(sid)
      setSess(s)
      if (s.state === 'failed') setStep('blocked')
      else await launch(sid)
    } finally { setBusy(false) }
  }, [sess?.session_id, launch])

  /** Paste-a-key is still a METHOD on the ladder, so it ends the same way
   *  every other method does: write, then PROBE. A vendor that accepts the
   *  POST is not proof the connection reads. */
  const saveKey = useCallback(async () => {
    const sid = sess?.session_id
    const slug = sess?.method?.slug
    const own = sess?.method?.needs_address
    const address = (typedAddress ?? sess?.method?.address ?? '').trim()
    if (!sid || !slug || !apiKey.trim() || (own && !address)) return
    setBusy(true); setError(null)
    try {
      const r = await rotateApiKey(slug, apiKey.trim(), own ? address : undefined, sess?.method?.key_for)
      if (r.ok === false) { setError(r.error || 'That key was rejected.'); return }
      setApiKey('')
      const s = await verifyConnect(sid)
      setSess(s)
      if (s.state !== 'connected') {
        setError(s.message || 'Neo could not confirm the connection.')
      }
    } catch (e: unknown) {
      setError(String((e as Error)?.message || e))
    } finally { setBusy(false) }
  }, [sess, apiKey, typedAddress])

  const askAdmin = useCallback(async () => {
    setBusy(true)
    try {
      const r = await requestConnectAccess(appId)
      setAsked((r.approvers || []).map(a => a.name || a.email))
    } catch (e: unknown) {
      setError(String((e as Error)?.message || e))
    } finally { setBusy(false) }
  }, [appId])

  const close = useCallback(() => {
    try { popupRef.current?.close() } catch { /* already gone */ }
    popupRef.current = null
    const sid = sidRef.current
    if (sid && sess?.state !== 'connected') cancelConnect(sid).catch(() => {})
    onClose()
  }, [onClose, sess?.state])

  const app = desc?.app
  const org = desc?.org_setup ?? null
  // The save's own answer: `org` is still the one from before it for a moment.
  const stillMissing = saved?.missing ?? []
  const setupRow = org && setup?.rows.find(r => r.slug === org.slug)
  const canSetUp = org && !org.can_manage && org.can_set_up.length > 0
    ? names(org.can_set_up) : ''
  const gate = desc ? sheetGate(desc) : 'connect'
  const view = desc ? accessView(desc) : { mode: 'capabilities' as const, items: [] }
  const chosen = sess?.method ?? desc?.chosen ?? null
  const blocked = (desc?.methods || []).filter(m => m.status === 'unavailable')
  const human = sess?.state === 'needs_human'
    ? HUMAN[sess.reason || 'sign_in'] ?? HUMAN.sign_in
    : null

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={`Connect ${app?.name || appId}`}
      className="va-fixed fixed inset-0 z-[130] flex items-end justify-center bg-black/55 backdrop-blur-sm sm:items-center"
      onClick={e => { if (e.target === e.currentTarget) close() }}
    >
      <div className="va-cap flex max-h-[92vh] w-full max-w-[30rem] flex-col overflow-hidden rounded-t-3xl border border-line bg-surface shadow-soft sm:rounded-3xl">
        <header className="flex items-center gap-2 border-b border-line px-4 py-3">
          {onBack && step === 'intro' ? (
            <button
              type="button" onClick={() => { close(); onBack() }} aria-label="Back to apps"
              className="inline-flex size-8 items-center justify-center rounded-pill text-ink-muted transition hover:bg-bubble hover:text-ink"
            >
              <CaretLeft size={16} weight="bold" />
            </button>
          ) : (
            <button
              type="button" onClick={close} aria-label="Close"
              className="inline-flex size-8 items-center justify-center rounded-pill text-ink-muted transition hover:bg-bubble hover:text-ink"
            >
              <X size={16} weight="bold" />
            </button>
          )}
          <h2 className="flex-1 text-center text-[14px] font-medium text-ink">
            {step === 'done' ? 'Connected'
              : step === 'blocked' ? (sess ? 'Not connected' : 'No way in yet')
              : step === 'add_back' ? `Add ${app?.name || ''} back`
              : step === 'setup' || step === 'setup_done' ? `${app?.name || ''} for everyone`.trim()
              : `Connect ${app?.name || ''}`.trim()}
          </h2>
          <span className="size-8" />
        </header>

        <div className="min-h-0 flex-1 overflow-y-auto">
          {error && (
            <p className="m-4 rounded-xl bg-orange-soft px-3 py-2 text-[12px] text-orange-deep">{error}</p>
          )}

          {!desc && !error && (
            <div className="space-y-3 p-6" aria-busy="true">
              <span className="block h-10 w-10 animate-pulse rounded-2xl bg-line" />
              <span className="block h-3.5 w-40 animate-pulse rounded-pill bg-line" />
              <span className="block h-3 w-full animate-pulse rounded-pill bg-line" />
            </div>
          )}

          {/* ---- Screen 2: one button, and what Neo will be able to do ---- */}
          {desc && step === 'intro' && (
            <div className="p-5">
              <div className="flex flex-col items-center text-center">
                <AppLogo slug={app?.icon || appId} name={app?.name || appId} />
                <h3 className="mt-3 text-[20px] font-semibold leading-tight text-ink">{app?.name}</h3>
                <p className="mt-1 text-[13px] leading-snug text-ink-muted">{app?.description}</p>
              </div>
              {gate === 'ask_admin' && (
                <p className="mt-4 rounded-xl bg-orange-soft px-3 py-2.5 text-[13px] leading-snug text-orange-deep">
                  {org?.state === 'removed'
                    ? `${app?.name} was removed from this Neo.`
                    : `${app?.name} is not set up for everyone here yet.`}{' '}
                  {canSetUp ? `${canSetUp} can do that.` : 'A super admin can do that.'}{' '}
                  Tap below and Neo will ask for you.
                </p>
              )}
              <h4 className="mt-5 px-1 text-2xs font-medium uppercase tracking-wide text-ink-muted">
                {view.mode === 'access' ? 'What you are allowing' : 'What Neo will be able to do'}
              </h4>
              <ul className="mt-2 divide-y divide-line rounded-2xl border border-line" data-testid="access-list">
                {view.items.map((it, i) => (
                  <li key={i} className="flex items-start gap-2.5 px-3.5 py-2.5">
                    {it.kind === 'limit' ? (
                      <Lock size={15} className="mt-0.5 shrink-0 text-ink-muted" />
                    ) : it.kind === 'write' ? (
                      <PencilSimple size={15} weight="bold" className="mt-0.5 shrink-0 text-blue" />
                    ) : it.kind === 'other' ? (
                      <Question size={15} weight="bold" className="mt-0.5 shrink-0 text-orange" />
                    ) : (
                      <CheckCircle size={15} weight="fill" className="mt-0.5 shrink-0 text-green" />
                    )}
                    <span className="text-[13px] leading-snug text-ink">{it.text}</span>
                  </li>
                ))}
              </ul>
              {view.mode === 'access' && (
                <p className="mt-2 flex items-center gap-1.5 px-1 text-2xs text-ink-muted">
                  <Lock size={12} />
                  Neo only acts as you, and anything it sends waits for your tap.
                </p>
              )}
            </div>
          )}

          {/* ---- An admin's part: add it back, set it up for everyone ---- */}
          {desc && step === 'add_back' && (
            <div className="p-6 text-center">
              <span className="flex justify-center"><AppLogo slug={app?.icon || appId} name={app?.name || appId} /></span>
              <h3 className="mt-3 text-[18px] font-semibold text-ink">{app?.name} was removed from this Neo</h3>
              <p className="mt-2 text-[13px] leading-snug text-ink-muted">
                Add it back for everyone. Each person has their own sign-in to it.
              </p>
            </div>
          )}
          {desc && step === 'setup' && (
            <div className="p-5">
              <h3 className="text-[18px] font-semibold leading-tight text-ink">
                {org?.state === 'ready' ? `Replace the ${app?.name} key` : `Set up ${app?.name} for everyone`}
              </h3>
              <p className="mt-1 text-[13px] leading-snug text-ink-muted">
                You do this once. After that each person has one button, Connect, for their own sign-in.
              </p>
              <div className="mt-4">
                {org?.settings ? (
                  <Link
                    to={org.settings} onClick={onClose}
                    className="block rounded-pill bg-ink px-4 py-3 text-center text-[15px] font-semibold text-canvas transition hover:brightness-110"
                  >
                    Open Sign-in apps in Settings
                  </Link>
                ) : setupRow ? (
                  <AppSetupForm
                    row={setupRow} name={app?.name} origin={setup!.origin}
                    replacing={org?.state === 'ready'} onSaved={r => void setupSaved(r)}
                  />
                ) : setup ? (
                  <p className="text-[13px] text-ink-muted">Neo has no setup steps for {app?.name}.</p>
                ) : !error && (
                  <span className="block h-24 animate-pulse rounded-2xl bg-line" aria-busy="true" />
                )}
              </div>
            </div>
          )}
          {step === 'setup_done' && (
            <div className="p-6 text-center" role="status">
              <CheckCircle size={40} weight="fill" className="mx-auto text-green" />
              <h3 className="mt-3 text-[19px] font-semibold text-ink">
                {stillMissing.length ? 'Saved' : `${app?.name} is set up for everyone`}
              </h3>
              {(saved?.workspace || saved?.bot) && (
                <p className="mt-1 text-[13px] text-ink-muted">
                  {[saved.workspace && `Workspace ${saved.workspace}`, saved.bot && `bot ${saved.bot}`]
                    .filter(Boolean).join(', ')}
                </p>
              )}
              {stillMissing.length > 0 && (
                <p className="mt-2 text-[13px] text-orange-deep">Still missing: {stillMissing.join(', ')}.</p>
              )}
              {saved?.next && <p className="mt-3 text-[13px] leading-snug text-ink-soft">{saved.next}</p>}
              {saved?.notes?.map((n, i) => (
                <p key={i} className="mt-2 text-[12px] leading-snug text-ink-muted">{n}</p>
              ))}
            </div>
          )}

          {/* ---- Screen 3: Neo picks the way in, and shows its work ---- */}
          {desc && step === 'methods' && (
            <div className="p-5">
              <h3 className="text-[18px] font-semibold leading-tight text-ink">
                How Neo will connect
              </h3>
              <p className="mt-1 text-[13px] leading-snug text-ink-muted">
                Neo tries the strongest connection first and falls back on its own.
              </p>
              <ul className="mt-3 divide-y divide-line rounded-2xl border border-line">
                {(desc.methods || []).map(m => (
                  <MethodRow key={m.slug + m.type} m={m} active={m.type === chosen?.type} />
                ))}
              </ul>
              {blocked.length > 0 && chosen && (
                <p className="mt-3 rounded-xl bg-blue-soft px-3 py-2.5 text-[12px] leading-snug text-blue-deep">
                  <strong className="font-semibold">You can upgrade later.</strong>{' '}
                  When {blocked[0].label} is set up, Neo switches to it automatically.
                  You won't redo this.
                </p>
              )}
            </div>
          )}

          {/* ---- Screen 4: where it runs, in plain words ---- */}
          {step === 'runtime' && (
            <div className="p-5">
              <h3 className="text-[18px] font-semibold leading-tight text-ink">Where should it run?</h3>
              <p className="mt-1 text-[13px] leading-snug text-ink-muted">
                Signing in from your own computer trips fewer security checks.
              </p>
              <ul className="mt-3 flex flex-col gap-2">
                {devices.map(d => (
                  <li key={d.label}>
                    <button
                      type="button"
                      onClick={() => { setRuntime(d.label); launch(sess!.session_id, d.label) }}
                      className={clsx('flex w-full items-center gap-3 rounded-2xl border px-3.5 py-3 text-left transition',
                        runtime === d.label ? 'border-blue bg-blue-soft' : 'border-line hover:bg-bubble')}
                    >
                      <Desktop size={18} className="shrink-0 text-ink-soft" />
                      <span className="min-w-0 flex-1">
                        <span className="block text-[14px] font-medium text-ink">{d.label}</span>
                        <span className="block text-[12px] text-ink-muted">
                          Your own Chrome. Fewest checks.
                        </span>
                      </span>
                    </button>
                  </li>
                ))}
                <li>
                  <button
                    type="button"
                    onClick={() => { setRuntime('vps'); launch(sess!.session_id, 'vps') }}
                    className="flex w-full items-center gap-3 rounded-2xl border border-line px-3.5 py-3 text-left transition hover:bg-bubble"
                  >
                    <DeviceMobile size={18} className="shrink-0 text-ink-soft" />
                    <span className="min-w-0 flex-1">
                      <span className="block text-[14px] font-medium text-ink">Neo's browser</span>
                      <span className="block text-[12px] text-ink-muted">
                        Works from any device, including your phone.
                      </span>
                    </span>
                  </button>
                </li>
              </ul>
            </div>
          )}

          {/* ---- Screen 13: an API-key app, in the SAME wizard ---- */}
          {step === 'key' && (
            <div className="p-5">
              <h3 className="text-[18px] font-semibold leading-tight text-ink">
                Paste your {sess?.app_name} key
              </h3>
              <p className="mt-1 text-[13px] leading-snug text-ink-muted">
                {chosen?.key_help
                  || `${sess?.app_name} gives you a key instead of a sign-in window.`}
              </p>
              {chosen?.key_url && (
                <a
                  href={chosen.key_url} target="_blank" rel="noreferrer"
                  className="mt-2 inline-block text-[13px] font-medium text-blue hover:underline"
                >
                  Where to find it →
                </a>
              )}
              {chosen?.needs_address && (
                <label className="mt-4 block text-[13px] font-medium text-ink">
                  Web address of your {sess?.app_name}
                  <input
                    type="url"
                    autoComplete="off"
                    autoCapitalize="off"
                    spellCheck={false}
                    value={typedAddress ?? chosen.address ?? ''}
                    onChange={e => setTypedAddress(e.target.value)}
                    placeholder="https://name.example.com"
                    className="mt-1.5 w-full rounded-2xl border border-line bg-canvas px-3.5 py-3 text-[13px] font-normal text-ink outline-none transition focus:border-blue"
                  />
                </label>
              )}
              <label className="mt-4 block">
                <span className="sr-only">{sess?.app_name} API key</span>
                <input
                  type="password"
                  autoComplete="off"
                  spellCheck={false}
                  value={apiKey}
                  onChange={e => setApiKey(e.target.value)}
                  onKeyDown={e => { if (e.key === 'Enter') saveKey() }}
                  placeholder="Paste the key"
                  className="w-full rounded-2xl border border-line bg-canvas px-3.5 py-3 font-mono text-[13px] text-ink outline-none transition focus:border-blue"
                />
              </label>
              <p className="mt-2 flex items-start gap-1.5 text-2xs leading-snug text-ink-muted">
                <Lock size={13} className="mt-0.5 shrink-0" />
                Neo checks the key against {sess?.app_name} before saving it, and
                never shows it back to you.
              </p>
            </div>
          )}

          {/* ---- Screens 5-8: the live sign-in, and the hand-backs ---- */}
          {step === 'live' && sess && (
            <div>
              {human && (
                <div className="border-b border-line bg-blue-soft px-4 py-3">
                  <p className="text-[13px] font-semibold text-blue">{human.title}</p>
                  <p className="mt-0.5 text-[12px] leading-snug text-blue">
                    {sess.message || human.body(sess.app_name)}
                  </p>
                </div>
              )}
              {sess.state === 'verifying' && (
                <div className="border-b border-line bg-bubble px-4 py-3">
                  <p className="text-[13px] font-medium text-ink">Checking it worked…</p>
                  <p className="mt-0.5 text-[12px] leading-snug text-ink-muted">
                    Neo is loading a signed-in page to confirm. It won't claim success
                    just because a window closed.
                  </p>
                </div>
              )}
              {/* The sign-in happens in the popup; THIS panel is the
                  narration. Neo says what it is doing and what it is
                  waiting for, which is the part a bare provider window
                  never gave anyone. */}
              <div className="p-6 text-center">
                {!human && sess.state !== 'verifying' && (
                  <CircleNotch size={26} className="mx-auto animate-spin text-ink-muted" />
                )}
                {/* The banner above already carries the ask. Repeating
                    `sess.message` here printed the same sentence twice, one
                    under the other — so when there IS a banner this line says
                    the one thing the banner doesn't: where to do it. */}
                <p className="mt-3 text-[13px] leading-snug text-ink-soft">
                  {human
                    ? `Do it in the ${sess.app_name} window Neo opened. This picks back up on its own.`
                    : sess.message || `Finish signing in to ${sess.app_name} in the window Neo opened.`}
                </p>
                {(sess.stream_url || sess.redirect_url) && (
                  <button
                    type="button"
                    onClick={() => openStream((sess.stream_url || sess.redirect_url)!)}
                    className="mt-4 rounded-pill border border-line px-4 py-2 text-[13px] font-medium text-ink-soft transition hover:bg-bubble"
                  >
                    {popupBlocked ? 'Open the sign-in window' : 'Bring the window back'}
                  </button>
                )}
                {popupBlocked && (
                  <p className="mt-2 text-2xs leading-snug text-orange">
                    Your browser blocked the window. Tap above to open it.
                  </p>
                )}
              </div>
              <p className="flex items-center justify-center gap-1.5 px-4 py-2.5 text-center text-2xs text-ink-muted">
                <ShieldCheck size={13} />
                Neo watches for a successful session. It never reads your password.
              </p>
            </div>
          )}

          {/* ---- Screen 9: connected, and what to do with it ---- */}
          {step === 'done' && (
            <div className="p-6 text-center">
              <CheckCircle size={40} weight="fill" className="mx-auto text-green" />
              <h3 className="mt-3 text-[19px] font-semibold text-ink">
                {sess?.app_name || app?.name} is connected
              </h3>
              {sess?.account && (
                <p className="mt-1 text-[13px] text-ink-muted">as {sess.account}</p>
              )}
              <p className="mt-3 text-[13px] leading-snug text-ink-soft">
                Ask Neo something that needs it — it will use this connection from now on.
              </p>
              {chosen?.type === 'browser' && blocked.length > 0 && (
                <p className="mt-4 rounded-xl bg-bubble px-3 py-2.5 text-left text-[12px] leading-snug text-ink-muted">
                  This is a browser session, so it will expire eventually. When{' '}
                  {blocked[0].label} is set up, Neo moves over to it on its own.
                </p>
              )}
            </div>
          )}

          {/* ---- Screen 10: the honest worst case ---- */}
          {step === 'blocked' && (
            <div className="p-6">
              <Warning size={34} weight="fill" className="mx-auto text-orange" />
              <h3 className="mt-3 text-center text-[18px] font-semibold text-ink">
                Neo can't connect {app?.name} yet
              </h3>
              <p className="mt-2 text-center text-[13px] leading-snug text-ink-muted">
                {sess?.message || blocked[0]?.reason ||
                  'Every way in needs something this account doesn\'t have.'}
              </p>
              {asked ? (
                <p className="mt-4 rounded-xl bg-green-soft px-3 py-2.5 text-center text-[12px] leading-snug text-green-deep">
                  {askedLine(asked, canSetUp)}
                </p>
              ) : (desc?.methods || []).length > 1 ? (
                // Only worth a list when there is more than one way in. With
                // a single method the row repeats the paragraph above it
                // word for word, which reads as a stutter, not as detail.
                <ul className="mt-4 divide-y divide-line rounded-2xl border border-line">
                  {(desc?.methods || []).map(m => (
                    <MethodRow key={m.slug + m.type} m={m} active={false} />
                  ))}
                </ul>
              ) : null}
            </div>
          )}
        </div>

        {/* ---- one primary action, always ---- */}
        <footer className="flex flex-col gap-2 border-t border-line p-4">
          {step === 'intro' && gate === 'ask_admin' && !asked && (
            <AccentButton size="lg" disabled={busy || !desc} onClick={askAdmin}>
              {busy ? 'Sending…' : 'Ask my admin'}
            </AccentButton>
          )}
          {step === 'intro' && gate === 'ask_admin' && asked && (
            <>
              <p className="rounded-xl bg-green-soft px-3 py-2.5 text-center text-[12px] leading-snug text-green-deep">
                {askedLine(asked, canSetUp)}
              </p>
              <button
                type="button" onClick={onClose}
                className="rounded-pill bg-ink px-4 py-3 text-[15px] font-semibold text-canvas transition hover:brightness-110"
              >
                Done
              </button>
            </>
          )}
          {step === 'intro' && gate !== 'ask_admin' && (
            <>
              <AccentButton size="lg" disabled={busy || !desc?.chosen} onClick={() => begin()}>
                {busy ? 'Starting…' : `Connect ${app?.name || ''}`.trim()}
              </AccentButton>
              <button
                type="button" onClick={() => setStep('methods')}
                className="rounded-pill px-4 py-2 text-[13px] text-ink-muted transition hover:text-ink"
              >
                Choose how Neo connects →
              </button>
              {org?.can_manage && org.state !== 'removed' && (
                <button
                  type="button" onClick={() => setStep('setup')}
                  className="rounded-pill px-4 py-2 text-[13px] text-ink-muted transition hover:text-ink"
                >
                  {org.state === 'ready' ? 'Replace key for everyone' : 'Finish setting up for everyone'}
                </button>
              )}
            </>
          )}
          {step === 'add_back' && (
            <AccentButton size="lg" disabled={busy} onClick={addBack}>
              {busy ? 'Adding…' : `Add ${app?.name} back`}
            </AccentButton>
          )}
          {step === 'setup_done' && (
            <>
              {gate === 'connect' && desc?.chosen && desc.chosen.status !== 'connected' && (
                <AccentButton size="lg" disabled={busy} onClick={() => begin()}>
                  Connect your own {app?.name}
                </AccentButton>
              )}
              <button
                type="button" onClick={close}
                className="rounded-pill px-4 py-2 text-[13px] text-ink-muted transition hover:text-ink"
              >
                Done
              </button>
            </>
          )}
          {step === 'setup' && (
            <button
              type="button" onClick={close}
              className="rounded-pill px-4 py-2 text-[13px] text-ink-muted transition hover:text-ink"
            >
              Cancel
            </button>
          )}
          {step === 'methods' && (
            <>
              <AccentButton size="lg" disabled={busy || !chosen}
                onClick={() => begin(chosen?.type)}>
                Continue with {chosen?.label || 'the best method'}
              </AccentButton>
              {blocked.length > 0 && (
                <button
                  type="button" disabled={busy} onClick={askAdmin}
                  className="rounded-pill px-4 py-2 text-[13px] text-ink-muted transition hover:text-ink"
                >
                  Ask my admin for {blocked[0].label} instead
                </button>
              )}
            </>
          )}
          {step === 'live' && (
            <>
              <AccentButton size="lg" disabled={busy} onClick={check}>
                {busy ? 'Checking…' : "I'm signed in"}
              </AccentButton>
              {sess?.next_method && (
                <button
                  type="button" disabled={busy} onClick={tryNext}
                  className="rounded-pill px-4 py-2 text-[13px] text-ink-muted transition hover:text-ink"
                >
                  This isn't working — try {sess.next_method.label}
                </button>
              )}
            </>
          )}
          {step === 'key' && (
            <>
              <AccentButton size="lg" disabled={busy || !apiKey.trim()
                || (chosen?.needs_address && !(typedAddress ?? chosen.address ?? '').trim())} onClick={saveKey}>
                {busy ? 'Checking the key…' : 'Save and connect'}
              </AccentButton>
              {sess?.next_method && (
                <button
                  type="button" disabled={busy} onClick={tryNext}
                  className="rounded-pill px-4 py-2 text-[13px] text-ink-muted transition hover:text-ink"
                >
                  I don't have a key — try {sess.next_method.label}
                </button>
              )}
            </>
          )}
          {step === 'done' && (
            <button
              type="button" onClick={onClose}
              className="rounded-pill bg-ink px-4 py-3 text-[15px] font-semibold text-canvas transition hover:brightness-110"
            >
              Done
            </button>
          )}
          {step === 'blocked' && !asked && (
            <AccentButton size="lg" disabled={busy} onClick={askAdmin}>
              {busy ? 'Sending…' : 'Ask for access'}
            </AccentButton>
          )}
          {step === 'blocked' && asked && (
            <button
              type="button" onClick={onClose}
              className="rounded-pill bg-ink px-4 py-3 text-[15px] font-semibold text-canvas transition hover:brightness-110"
            >
              Done
            </button>
          )}
        </footer>
      </div>
    </div>
  )
}
