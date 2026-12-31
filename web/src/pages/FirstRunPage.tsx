import { useEffect, useMemo, useState } from 'react'
import clsx from 'clsx'

/**
 * First-run wizard — /app/setup?token=<installer one-time token>.
 *
 * Rendered WITHOUT the app chrome and WITHOUT lib/api (whose 401 handler
 * bounces to /login): nobody is signed in yet, because there is nobody to sign
 * in as. The server (neo/web/routes/first_run.py) is the gate — this page is
 * reachable only while no admin exists AND only with the installer's token —
 * and every step is submitted ONCE at the end, validated all-or-nothing.
 *
 * Secrets typed here (the admin password, a Claude seat token, an org API
 * key) are POSTed once and never shown back; the response carries only
 * "connected"/"stored" booleans.
 *
 * Two factors, two channels: the link is one, a six-digit code
 * emailed to the administrator address is the other. The address is fixed
 * server-side (installer prefill, or pinned once here); "Verify your email"
 * comes first and the rest of the wizard stays locked until it succeeds. The
 * verification nonce lives only in this page's memory and is spent by
 * /complete; a reload means verifying again.
 */

type Policy = 'seat_only' | 'seat_then_api_key' | 'api_key_only'

interface Status {
  open: boolean
  token_valid: boolean
  // Only ever set for the real token's holder: the link was right but is past 24h.
  token_expired?: boolean
  // The installer pinned the admin address server-side; /setup cannot change it.
  admin_email_pinned?: boolean
  defaults?: Record<string, unknown>
  // Answers the installer asked in the terminal; suggestions the admin confirms.
  prefill?: { admin_email?: string; admin_name?: string; timezone?: string }
  sign_in_methods?: { password: boolean; google: boolean; microsoft: boolean }
  password_min_length?: number
  // Emailed setup code (absent/false when NEO_SETUP_EMAIL_CODE=off).
  email_code_required?: boolean
  masked_email?: string
  email_source?: 'installer' | 'pinned' | ''
  needs_email?: boolean
  email_verified?: boolean
  resend_in?: number
  state_error?: string
  state_error_detail?: string
  // Emailed link: the terminal's setup code comes first. Until it is proven
  // the server says nothing else (no defaults, prefill or address).
  setup_code_required?: boolean
  setup_code_verified?: boolean
  setup_code_state?: 'ok' | 'missing' | 'burned' | 'unreadable'
  delivery?: { available: boolean; method: 'smtp' | 'relay' | 'console' | null; guidance?: string }
}

interface ApiError { error?: string; detail?: string; attempts_left?: number; retry_after?: number; reason?: string }

/** Copy keyed on the server's stable error codes (neo/core/setup_code.py). */
function codeErrorCopy(j: ApiError, status: number): string {
  switch (j.error) {
    case 'rate_limited':
      return `Too many requests. Wait ${j.retry_after ?? 60} seconds before asking for another code.`
    case 'send_limit_reached':
      return 'This setup link has used up its codes. Re-run the installer for a fresh link.'
    case 'expired':
      return 'That code has expired. Email yourself a new one.'
    case 'too_many_attempts':
      return 'Too many wrong codes. That code no longer works; email yourself a new one.'
    case 'wrong_code':
      return j.attempts_left != null
        ? `That code is not right. ${j.attempts_left} ${j.attempts_left === 1 ? 'try' : 'tries'} left.`
        : 'That code is not right.'
    case 'no_code':
      return 'Email yourself a code first.'
    case 'no_mail_delivery':
      return j.detail || 'This server has no way to send email yet.'
    case 'delivery_failed':
      return `The code could not be sent${j.reason ? ` (${j.reason})` : ''}. ${j.detail || 'Try again in a minute.'}`
    case 'email_fixed':
      return j.detail || 'The administrator email is already fixed for this setup.'
    case 'bad_email':
      return 'Enter a valid email address.'
    case 'state_unreadable':
      return j.detail || 'Setup state on the server is unreadable. Re-run the installer.'
    case 'email_not_verified':
      return 'Your email verification expired. Verify again to finish setup.'
    case 'setup_code_required':
      return 'Enter the setup code shown in your terminal first.'
    case 'setup_code_burned':
      return j.detail || 'Too many wrong setup codes. On the server, run sudo neo-setup resend for a new link and code.'
    case 'setup_code_missing':
      return j.detail || 'This link was issued before setup codes existed. On the server, run sudo neo-setup resend.'
    default:
      return j.detail || j.error || `Request failed (${status})`
  }
}

interface Form {
  org_name: string
  org_kind: 'organization' | 'personal'
  admin_name: string
  admin_email: string
  admin_password: string
  admin_password2: string
  timezone: string
  auth_google_enabled: boolean
  auth_microsoft_enabled: boolean
  ai_billing_policy: Policy
  seat_token: string
  api_key: string
  access_mode: 'domain' | 'tailscale'
  public_base_url: string
  update_mode: 'manual' | 'auto'
  update_channel: 'stable' | 'beta'
  share_usage_stats: boolean
  allow_neo_mods: boolean
}

const BASE_STEPS = ['Organization', 'Administrator', 'Sign-in', 'AI', 'Connectors', 'Operations', 'Review'] as const
const VERIFY = 'Verify your email' as const
type StepName = typeof VERIFY | typeof BASE_STEPS[number]

const POLICY_COPY: Record<Policy, string> = {
  seat_only: 'Only Claude seats. No API key is ever billed; a turn with no working seat waits for a reconnect.',
  seat_then_api_key: 'Use the person’s Claude seat first, and the organization API key when there is no seat.',
  api_key_only: 'Always bill the organization API key.',
}

const input = 'w-full rounded-md border border-neutral-300 bg-white px-3 py-2 text-sm dark:border-neutral-700 dark:bg-neutral-900'
const label = 'block text-sm font-medium mb-1'

function Toggle({ checked, onChange, title, desc }: {
  checked: boolean; onChange: (v: boolean) => void; title: string; desc: string
}) {
  return (
    <label className="flex items-start gap-3 py-2">
      <input type="checkbox" className="mt-1" checked={checked} onChange={e => onChange(e.target.checked)} />
      <span>
        <span className="block text-sm font-medium">{title}</span>
        <span className="block text-xs text-neutral-500">{desc}</span>
      </span>
    </label>
  )
}

export function FirstRunPage() {
  const token = useMemo(() => new URLSearchParams(window.location.search).get('token') || '', [])
  const [status, setStatus] = useState<Status | null>(null)
  const [step, setStep] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})
  const [done, setDone] = useState<{ next: string; seat: boolean; key: boolean } | null>(null)
  const [f, setF] = useState<Form>({
    org_name: '', org_kind: 'organization',
    admin_name: '', admin_email: '', admin_password: '', admin_password2: '',
    timezone: browserTimeZone(),
    auth_google_enabled: false, auth_microsoft_enabled: false,
    ai_billing_policy: 'seat_then_api_key', seat_token: '', api_key: '',
    access_mode: 'domain', public_base_url: typeof window !== 'undefined' ? window.location.origin : '',
    update_mode: 'manual', update_channel: 'stable',
    share_usage_stats: false, allow_neo_mods: false,
  })
  const set = <K extends keyof Form>(k: K, v: Form[K]) => setF(prev => ({ ...prev, [k]: v }))

  // --- emailed setup code -------------------------------------------------
  const [verification, setVerification] = useState<string | null>(null)
  const [maskedEmail, setMaskedEmail] = useState('')
  const [pinEmail, setPinEmail] = useState('')
  const [needsEmail, setNeedsEmail] = useState(false)
  const [code, setCode] = useState('')
  const [codeSent, setCodeSent] = useState(false)
  const [cooldown, setCooldown] = useState(0)
  const [codeMsg, setCodeMsg] = useState<string | null>(null)
  const [codeErr, setCodeErr] = useState<string | null>(null)
  // Proof of the terminal's setup code: memory only, never storage or the URL.
  const [proof, setProof] = useState<string | null>(null)
  const codeRequired = !!status?.email_code_required
  const emailLocked = codeRequired || !!status?.admin_email_pinned
  const STEPS: readonly StepName[] = codeRequired ? [VERIFY, ...BASE_STEPS] : BASE_STEPS

  useEffect(() => {
    if (cooldown <= 0) return
    const t = setTimeout(() => setCooldown(c => Math.max(0, c - 1)), 1000)
    return () => clearTimeout(t)
  }, [cooldown])

  const headers = (): Record<string, string> => (
    proof ? { 'Content-Type': 'application/json', 'X-Neo-Setup-Proof': proof } : { 'Content-Type': 'application/json' })

  const post = async (path: string, payload: Record<string, unknown>) => {
    const r = await fetch(path, {
      method: 'POST', credentials: 'same-origin', cache: 'no-store',
      headers: headers(), body: JSON.stringify({ token, ...payload }),
    })
    const j = await r.json().catch(() => ({}))
    // The proof lapsed (30 min) or the code was replaced: back to the code.
    if (j.error === 'setup_code_required') setProof(null)
    return { r, j }
  }

  const pinAddress = async () => {
    setBusy(true); setCodeErr(null)
    try {
      const { r, j } = await post('/api/first-run/admin-email', { admin_email: pinEmail.trim() })
      if (!r.ok) { setCodeErr(codeErrorCopy(j, r.status)); return }
      setMaskedEmail(j.masked_email || '')
      setNeedsEmail(false)
    } catch (e) {
      setCodeErr(e instanceof Error ? e.message : 'Request failed')
    } finally {
      setBusy(false)
    }
  }

  const sendCode = async () => {
    setBusy(true); setCodeErr(null); setCodeMsg(null)
    try {
      const { r, j } = await post('/api/first-run/send-code', {})
      if (!r.ok) {
        if (j.retry_after) setCooldown(Number(j.retry_after) || 60)
        setCodeErr(codeErrorCopy(j, r.status))
        return
      }
      setCodeSent(true); setCode('')
      setCooldown(Number(j.resend_in) > 0 ? Number(j.resend_in) : 60)
      setCodeMsg(j.method === 'console'
        ? 'This server has no email set up, so the code is kept on the server. In a terminal there, run: sudo neo-setup show-code (it expires in 10 minutes).'
        : `We emailed a 6-digit code to ${j.masked_email || maskedEmail}. It expires in 10 minutes.`)
    } catch (e) {
      setCodeErr(e instanceof Error ? e.message : 'Request failed')
    } finally {
      setBusy(false)
    }
  }

  const verifyCode = async () => {
    setBusy(true); setCodeErr(null)
    try {
      const { r, j } = await post('/api/first-run/verify-code', { code })
      if (!r.ok) {
        setCodeErr(codeErrorCopy(j, r.status))
        if (j.error === 'too_many_attempts' || j.error === 'expired') setCode('')
        return
      }
      setVerification(j.verification)
      // The verified address is now the administrator address, full stop.
      setF(prev => ({ ...prev, admin_email: j.admin_email || prev.admin_email }))
      setCodeMsg(null); setCode('')
      setStep(1)
    } catch (e) {
      setCodeErr(e instanceof Error ? e.message : 'Request failed')
    } finally {
      setBusy(false)
    }
  }

  useEffect(() => {
    fetch(`/api/first-run/status?token=${encodeURIComponent(token)}`, {
      credentials: 'same-origin', cache: 'no-store',
      headers: proof ? { 'X-Neo-Setup-Proof': proof } : {},
    })
      .then(r => r.json())
      .then((s: Status) => {
        setStatus(s)
        setMaskedEmail(s.masked_email || '')
        setNeedsEmail(!!s.needs_email)
        if (s.resend_in && s.resend_in > 0) setCooldown(s.resend_in)
        const d = s.defaults || {}
        const pre = s.prefill || {}
        setF(prev => ({
          ...prev,
          org_name: (d.org_name as string) || prev.org_name,
          org_kind: (d.org_kind as Form['org_kind']) || prev.org_kind,
          access_mode: (d.access_mode as Form['access_mode']) || prev.access_mode,
          admin_email: pre.admin_email || prev.admin_email,
          admin_name: pre.admin_name || prev.admin_name,
          timezone: pre.timezone || prev.timezone,
          ai_billing_policy: (d.ai_billing_policy as Policy) || prev.ai_billing_policy,
          update_mode: (d.update_mode as Form['update_mode']) || prev.update_mode,
          update_channel: (d.update_channel as Form['update_channel']) || prev.update_channel,
          // Prefilled from the host this page was reached through; required.
          public_base_url: (d.public_base_url as string) || prev.public_base_url,
          // Contract: both default OFF regardless of what the server says.
          share_usage_stats: false,
          allow_neo_mods: false,
        }))
      })
      .catch(() => setStatus({ open: false, token_valid: false }))
  }, [token, proof])

  const minLen = status?.password_min_length ?? 10

  const stepError = (): string | null => {
    switch (STEPS[step]) {
      case 'Organization':
        return f.org_name.trim() ? null : 'Give the organization a name.'
      case VERIFY:
        return verification ? null : 'Verify your email to continue.'
      case 'Administrator':
        if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(f.admin_email.trim())) return 'Enter a valid email address.'
        if (f.admin_password.length < minLen) return `The password needs at least ${minLen} characters.`
        if (f.admin_password !== f.admin_password2) return 'The passwords do not match.'
        return null
      case 'AI':
        if (f.ai_billing_policy === 'api_key_only' && !f.api_key.trim()) return 'API key only needs an organization API key.'
        return null
      case 'Operations':
        if (!/^https?:\/\/[^/?#\s@]+/.test(f.public_base_url.trim())) return 'Enter the public address people open this instance at, starting with https://.'
        return null
      default:
        return null
    }
  }

  const submit = async () => {
    setBusy(true); setError(null); setFieldErrors({})
    const body: Record<string, unknown> = {
      token,
      org_name: f.org_name.trim(), org_kind: f.org_kind,
      admin_name: f.admin_name.trim(), admin_email: f.admin_email.trim(), admin_password: f.admin_password,
      ...(f.timezone ? { timezone: f.timezone } : {}),
      // Spent by the server; it uses the VERIFIED address, not admin_email above.
      ...(codeRequired ? { email_verification: verification } : {}),
      auth_password_enabled: true,
      auth_google_enabled: status?.sign_in_methods?.google ? f.auth_google_enabled : false,
      auth_microsoft_enabled: status?.sign_in_methods?.microsoft ? f.auth_microsoft_enabled : false,
      ai_billing_policy: f.ai_billing_policy,
      access_mode: f.access_mode, public_base_url: f.public_base_url.trim(),
      update_mode: f.update_mode, update_channel: f.update_channel,
      share_usage_stats: f.share_usage_stats, allow_neo_mods: f.allow_neo_mods,
    }
    if (f.seat_token.trim()) body.seat_token = f.seat_token.trim()
    if (f.api_key.trim()) body.api_key = f.api_key.trim()
    try {
      const r = await fetch('/api/first-run/complete', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store',
        headers: headers(), body: JSON.stringify(body),
      })
      const j = await r.json().catch(() => ({}))
      if (!r.ok) {
        if (j.error === 'setup_code_required' || j.error === 'setup_code_burned' || j.error === 'setup_code_missing') {
          setProof(null); setStep(0)
          setCodeErr(codeErrorCopy(j, r.status))
          return
        }
        if (j.error === 'email_not_verified') {
          // Nonce expired (30 min) or already spent: back to step one.
          setVerification(null); setCodeSent(false)
          setCodeErr(codeErrorCopy(j, r.status))
          setStep(0)
          return
        }
        setFieldErrors(j.fields || {})
        // Name each field: the one at fault may sit on an earlier step.
        const named = j.fields
          ? 'Some answers need fixing: ' + Object.entries(j.fields as Record<string, string>)
            .map(([k, v]) => `${k.replace(/_/g, ' ')} (${v})`).join('; ')
          : ''
        setError(j.detail || named || j.error || `Setup failed (${r.status})`)
        return
      }
      // Clear secrets from memory as soon as they are accepted.
      setF(prev => ({ ...prev, admin_password: '', admin_password2: '', seat_token: '', api_key: '' }))
      setDone({ next: j.next || '/app/', seat: !!j.seat_connected, key: !!j.api_key_stored })
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Setup failed')
    } finally {
      setBusy(false)
    }
  }

  const shell = (children: React.ReactNode) => (
    <main className="min-h-screen bg-neutral-50 px-4 py-10 text-neutral-900 dark:bg-neutral-950 dark:text-neutral-100">
      <div className="mx-auto max-w-xl rounded-xl border border-neutral-200 bg-white p-6 shadow-sm dark:border-neutral-800 dark:bg-neutral-900">
        {children}
      </div>
    </main>
  )

  if (!status) return shell(<p className="text-sm text-neutral-500">Checking this instance…</p>)
  if (!status.open) return shell(
    <>
      <h1 className="text-lg font-semibold">Setup is already complete</h1>
      <p className="mt-2 text-sm text-neutral-600">This instance has an administrator. <a className="underline" href="/login">Sign in</a> instead.</p>
    </>,
  )
  if (!status.token_valid && status.token_expired) return shell(
    <>
      <h1 className="text-lg font-semibold">This setup link has expired</h1>
      <p className="mt-2 text-sm text-neutral-600">Setup links last 24 hours. We can email a fresh one to the address this instance was installed for.</p>
      <ResendLink token={token} />
    </>,
  )
  if (!status.token_valid) return shell(
    <>
      <h1 className="text-lg font-semibold">Setup link required</h1>
      <p className="mt-2 text-sm text-neutral-600">Open the setup link from the email the installer sent you. It works once, for 24 hours, and only until the first administrator exists. On the server, <code>sudo neo-setup resend</code> emails a new one to the same address.</p>
    </>,
  )
  if (status.setup_code_required && !status.setup_code_verified) return shell(
    <SetupCodeGate token={token} state={status.setup_code_state} initialError={codeErr}
      onProof={p => { setCodeErr(null); setProof(p) }} />,
  )
  if (done) return shell(
    <>
      <h1 className="text-lg font-semibold">You’re set up</h1>
      <ul className="mt-3 list-disc pl-5 text-sm text-neutral-600">
        <li>You are signed in as the first administrator.</li>
        <li>Claude seat: {done.seat ? 'connected' : 'not connected (Settings → Claude seat)'}.</li>
        <li>Organization API key: {done.key ? 'stored' : 'none (add it in Settings → Models)'}.</li>
      </ul>
      <div className="mt-6 flex gap-3">
        <a className="rounded-md bg-echo-deep px-4 py-2 text-sm text-on-echo-deep" href="/app/">Open the app</a>
        <a className="rounded-md border px-4 py-2 text-sm" href={done.next}>Connect apps</a>
      </div>
    </>,
  )

  const err = (k: string) => fieldErrors[k] ? <p className="mt-1 text-xs text-red-600">{fieldErrors[k]}</p> : null
  const name = STEPS[step]
  const local = stepError()

  return shell(
    <>
      <p className="text-xs uppercase tracking-wide text-neutral-500">Step {step + 1} of {STEPS.length}</p>
      <h1 className="mb-4 text-lg font-semibold">{name}</h1>
      <ol className="mb-6 flex flex-wrap gap-1" aria-label="Setup steps">
        {STEPS.map((s, i) => (
          <li key={s} className={clsx('h-1 flex-1 rounded', i <= step ? 'bg-neutral-900 dark:bg-white' : 'bg-neutral-200 dark:bg-neutral-700')} title={s} />
        ))}
      </ol>

      {name === VERIFY && (
        <div className="space-y-4">
          <p className="text-sm text-neutral-600">
            The setup link is one key; a code emailed to the administrator address is the other.
            Nothing else unlocks until the code checks out.
          </p>
          {status.state_error && (
            <p role="alert" className="text-sm text-red-600">{codeErrorCopy({ error: status.state_error, detail: status.state_error_detail }, 503)}</p>
          )}
          {verification ? (
            <p className="text-sm text-green-700 dark:text-green-400">Verified: {f.admin_email}</p>
          ) : needsEmail ? (
            <div>
              <label className={label} htmlFor="pin_email">Administrator email</label>
              <input id="pin_email" type="email" autoComplete="email" className={input} value={pinEmail} onChange={e => setPinEmail(e.target.value)} />
              <p className="mt-1 text-xs text-neutral-500">The installer did not record one. It is fixed for this setup once you continue, so check it.</p>
              <button type="button" className="mt-3 rounded-md bg-echo-deep px-4 py-2 text-sm text-on-echo-deep disabled:opacity-40"
                disabled={busy || !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(pinEmail.trim())} onClick={pinAddress}>Use this address</button>
            </div>
          ) : status.delivery && !status.delivery.available ? (
            <div role="alert" className="rounded-md border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-200">
              <p className="font-medium">This server cannot send email yet.</p>
              <p className="mt-1 whitespace-pre-line text-xs">{status.delivery.guidance}</p>
            </div>
          ) : (
            <div className="space-y-3">
              {status.delivery?.method === 'console' ? (
                <p className="text-sm">This server has no email set up. The code for <span className="font-mono">{maskedEmail}</span> is kept on the server: press the button, then run <span className="font-mono">sudo neo-setup show-code</span> there.</p>
              ) : (
                <p className="text-sm">Code goes to <span className="font-mono">{maskedEmail}</span></p>
              )}
              <button type="button" className="rounded-md border px-4 py-2 text-sm disabled:opacity-40"
                disabled={busy || cooldown > 0} onClick={sendCode}>
                {status.delivery?.method === 'console'
                  ? (cooldown > 0 ? `New code in ${cooldown}s` : (codeSent ? 'New code' : 'Make a code on the server'))
                  : codeSent ? (cooldown > 0 ? `Resend in ${cooldown}s` : 'Resend code') : (cooldown > 0 ? `Email me a code (${cooldown}s)` : 'Email me a code')}
              </button>
              {codeSent && (
                <div>
                  <label className={label} htmlFor="setup_code">6-digit code</label>
                  <div className="flex gap-2">
                    <input id="setup_code" inputMode="numeric" autoComplete="one-time-code" maxLength={6}
                      className={clsx(input, 'font-mono tracking-widest')} value={code}
                      onChange={e => setCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
                      onKeyDown={e => { if (e.key === 'Enter' && code.length === 6 && !busy) verifyCode() }} />
                    <button type="button" className="rounded-md bg-echo-deep px-4 py-2 text-sm text-on-echo-deep disabled:opacity-40"
                      disabled={busy || code.length !== 6} onClick={verifyCode}>Verify</button>
                  </div>
                </div>
              )}
            </div>
          )}
          {codeMsg && <p className="text-sm text-neutral-600">{codeMsg}</p>}
          {codeErr && <p role="alert" className="text-sm text-red-600">{codeErr}</p>}
        </div>
      )}

      {name === 'Organization' && (
        <div className="space-y-4">
          <div>
            <label className={label} htmlFor="org_name">Organization name</label>
            <input id="org_name" className={input} value={f.org_name} onChange={e => set('org_name', e.target.value)} />
            {err('org_name')}
          </div>
          <fieldset>
            <legend className={label}>Kind</legend>
            {(['organization', 'personal'] as const).map(k => (
              <label key={k} className="mr-4 text-sm">
                <input type="radio" name="org_kind" checked={f.org_kind === k} onChange={() => set('org_kind', k)} /> {k === 'organization' ? 'An organization (several members)' : 'Just me'}
              </label>
            ))}
          </fieldset>
        </div>
      )}

      {name === 'Administrator' && (
        <div className="space-y-4">
          <div>
            <label className={label} htmlFor="admin_name">Your name</label>
            <input id="admin_name" className={input} value={f.admin_name} onChange={e => set('admin_name', e.target.value)} />
          </div>
          <div>
            <label className={label} htmlFor="admin_email">Your email</label>
            <input id="admin_email" type="email" autoComplete="username" className={clsx(input, emailLocked && 'bg-neutral-100 dark:bg-neutral-800')}
              value={f.admin_email} readOnly={emailLocked} onChange={e => { if (!emailLocked) set('admin_email', e.target.value) }} />
            {codeRequired && <p className="mt-1 text-xs text-neutral-500">Verified in step 1; it cannot be changed here.</p>}
            {!codeRequired && emailLocked && <p className="mt-1 text-xs text-neutral-500">The address this instance was installed for; it cannot be changed here.</p>}
            {err('admin_email')}
          </div>
          <div>
            <label className={label} htmlFor="timezone">Time zone</label>
            <select id="timezone" className={input} value={f.timezone} onChange={e => set('timezone', e.target.value)}>
              {timeZoneOptions(f.timezone).map(z => <option key={z} value={z}>{z}</option>)}
            </select>
            {err('timezone')}
          </div>
          <div>
            <label className={label} htmlFor="admin_password">Password (at least {minLen} characters)</label>
            <input id="admin_password" type="password" autoComplete="new-password" className={input} value={f.admin_password} onChange={e => set('admin_password', e.target.value)} />
            {err('admin_password')}
          </div>
          <div>
            <label className={label} htmlFor="admin_password2">Confirm password</label>
            <input id="admin_password2" type="password" autoComplete="new-password" className={input} value={f.admin_password2} onChange={e => set('admin_password2', e.target.value)} />
          </div>
        </div>
      )}

      {name === 'Sign-in' && (
        <div>
          <label className="flex items-start gap-3 py-2">
            <input type="checkbox" className="mt-1" checked disabled readOnly />
            <span>
              <span className="block text-sm font-medium">Email and password (always on during setup)</span>
              <span className="block text-xs text-neutral-500">You will sign in with the password you just chose. Turn it off later in Settings once another method works.</span>
            </span>
          </label>
          {status.sign_in_methods?.google
            ? <Toggle checked={f.auth_google_enabled} onChange={v => set('auth_google_enabled', v)} title="Google" desc="Uses this organization's own Google OAuth client." />
            : <p className="py-2 text-xs text-neutral-500">Google sign-in: no OAuth client configured on this server yet.</p>}
          {status.sign_in_methods?.microsoft
            ? <Toggle checked={f.auth_microsoft_enabled} onChange={v => set('auth_microsoft_enabled', v)} title="Microsoft" desc="Uses this organization's own app registration." />
            : <p className="py-2 text-xs text-neutral-500">Microsoft sign-in: no app registration configured on this server yet.</p>}
        </div>
      )}

      {name === 'AI' && (
        <div className="space-y-4">
          <fieldset>
            <legend className={label}>Billing policy</legend>
            {(Object.keys(POLICY_COPY) as Policy[]).map(p => (
              <label key={p} className="flex items-start gap-2 py-1 text-sm">
                <input type="radio" name="policy" className="mt-1" checked={f.ai_billing_policy === p} onChange={() => set('ai_billing_policy', p)} />
                <span><span className="font-mono text-xs">{p}</span><br /><span className="text-xs text-neutral-500">{POLICY_COPY[p]}</span></span>
              </label>
            ))}
            {err('ai_billing_policy')}
          </fieldset>
          {f.ai_billing_policy !== 'api_key_only' && (
            <div>
              <label className={label} htmlFor="seat_token">Connect Claude: your seat token (optional)</label>
              <input id="seat_token" type="password" autoComplete="off" className={input} value={f.seat_token} onChange={e => set('seat_token', e.target.value)} placeholder="from `claude setup-token`" />
              <p className="mt-1 text-xs text-neutral-500">Stored write-only for your account. It is never shown again.</p>
              {err('seat_token')}
            </div>
          )}
          {f.ai_billing_policy !== 'seat_only' && (
            <div>
              <label className={label} htmlFor="api_key">Organization API key {f.ai_billing_policy === 'api_key_only' ? '' : '(optional)'}</label>
              <input id="api_key" type="password" autoComplete="off" className={input} value={f.api_key} onChange={e => set('api_key', e.target.value)} placeholder="sk-ant-api…" />
              <p className="mt-1 text-xs text-neutral-500">Stored write-only. It is never shown again.</p>
              {err('api_key')}
            </div>
          )}
        </div>
      )}

      {name === 'Connectors' && (
        <p className="text-sm text-neutral-600">
          Mail, calendar, files and other apps are optional and connect from the existing setup wizard after you finish here
          (you will be signed in as the administrator). Skip this step for now.
        </p>
      )}

      {name === 'Operations' && (
        <div className="space-y-4">
          <fieldset>
            <legend className={label}>How members reach this instance</legend>
            {(['domain', 'tailscale'] as const).map(m => (
              <label key={m} className="mr-4 text-sm">
                <input type="radio" name="access_mode" checked={f.access_mode === m} onChange={() => set('access_mode', m)} /> {m === 'domain' ? 'Public domain' : 'Tailscale only'}
              </label>
            ))}
          </fieldset>
          <div>
            <label className={label} htmlFor="public_base_url">Public address (required)</label>
            <input id="public_base_url" className={input} required placeholder="https://neo.example.org" value={f.public_base_url} onChange={e => set('public_base_url', e.target.value)} />
            <p className="mt-1 text-xs text-neutral-500">Filled in from the address you opened this page at. Links in approval cards, invites and emails are built on it.</p>
            {err('public_base_url')}
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <label className={label} htmlFor="update_mode">Updates</label>
              <select id="update_mode" className={input} value={f.update_mode} onChange={e => set('update_mode', e.target.value as Form['update_mode'])}>
                <option value="manual">Manual (an admin taps)</option>
                <option value="auto">Automatic (in the window)</option>
              </select>
            </div>
            <div>
              <label className={label} htmlFor="update_channel">Channel</label>
              <select id="update_channel" className={input} value={f.update_channel} onChange={e => set('update_channel', e.target.value as Form['update_channel'])}>
                <option value="stable">Stable</option>
                <option value="beta">Beta</option>
              </select>
            </div>
          </div>
          <Toggle checked={f.share_usage_stats} onChange={v => set('share_usage_stats', v)} title="Share usage stats"
            desc="Report version and health (no content) to the publisher. Off by default." />
          <Toggle checked={f.allow_neo_mods} onChange={v => set('allow_neo_mods', v)} title="Let Neo change itself"
            desc="Lets super admins have the assistant change and ship this instance's code. Off by default." />
        </div>
      )}

      {name === 'Review' && (
        <dl className="grid grid-cols-[auto,1fr] gap-x-4 gap-y-1 text-sm">
          <dt className="text-neutral-500">Organization</dt><dd>{f.org_name} ({f.org_kind})</dd>
          <dt className="text-neutral-500">Administrator</dt><dd>{f.admin_email}</dd>
          <dt className="text-neutral-500">Sign-in</dt><dd>Password{f.auth_google_enabled ? ', Google' : ''}{f.auth_microsoft_enabled ? ', Microsoft' : ''}</dd>
          <dt className="text-neutral-500">AI billing</dt><dd>{f.ai_billing_policy}</dd>
          <dt className="text-neutral-500">Claude seat</dt><dd>{f.seat_token ? 'will connect' : 'none'}</dd>
          <dt className="text-neutral-500">API key</dt><dd>{f.api_key ? 'will store' : 'none'}</dd>
          <dt className="text-neutral-500">Access</dt><dd>{f.access_mode} · {f.public_base_url || '—'}</dd>
          <dt className="text-neutral-500">Updates</dt><dd>{f.update_mode} · {f.update_channel}</dd>
          <dt className="text-neutral-500">Usage stats</dt><dd>{f.share_usage_stats ? 'shared' : 'off'}</dd>
          <dt className="text-neutral-500">Self-modification</dt><dd>{f.allow_neo_mods ? 'allowed' : 'off'}</dd>
        </dl>
      )}

      {error && <p role="alert" className="mt-4 text-sm text-red-600">{error}</p>}
      {local && <p className="mt-4 text-xs text-neutral-500">{local}</p>}

      <div className="mt-6 flex justify-between">
        <button type="button" className="rounded-md border px-4 py-2 text-sm disabled:opacity-40" disabled={step === 0 || busy} onClick={() => setStep(s => s - 1)}>Back</button>
        {step < STEPS.length - 1
          ? <button type="button" className="rounded-md bg-echo-deep px-4 py-2 text-sm text-on-echo-deep disabled:opacity-40" disabled={!!local} onClick={() => setStep(s => s + 1)}>Next</button>
          : <button type="button" className="rounded-md bg-echo-deep px-4 py-2 text-sm text-on-echo-deep disabled:opacity-40" disabled={busy} onClick={submit}>{busy ? 'Setting up…' : 'Finish setup'}</button>}
      </div>
    </>,
  )
}

function browserTimeZone(): string {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC' } catch { return 'UTC' }
}

function timeZoneOptions(current: string): string[] {
  let zones: string[] = []
  try {
    const sv = (Intl as unknown as { supportedValuesOf?: (k: string) => string[] }).supportedValuesOf
    zones = sv ? sv('timeZone') : []
  } catch { zones = [] }
  if (!zones.length) zones = ['UTC', 'America/New_York', 'America/Chicago', 'America/Denver', 'America/Los_Angeles', 'Europe/London']
  if (!zones.includes('UTC')) zones = ['UTC', ...zones]
  return current && !zones.includes(current) ? [current, ...zones] : zones
}

/** The terminal half of an emailed link: the code `neo-setup` printed when the
 *  install finished. Asked BEFORE anything else; the server answers nothing
 *  past this point without the proof it returns. */
function SetupCodeGate({ token, state, initialError, onProof }: {
  token: string
  state?: Status['setup_code_state']
  initialError: string | null
  onProof: (proof: string) => void
}) {
  const [value, setValue] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(initialError)
  const [dead, setDead] = useState(state === 'burned' || state === 'missing' || state === 'unreadable')
  const deadCopy = state === 'missing'
    ? codeErrorCopy({ error: 'setup_code_missing' }, 403)
    : state === 'unreadable'
      ? codeErrorCopy({ error: 'state_unreadable', detail: 'Setup state on the server is unreadable. On the server, run sudo neo-setup resend.' }, 503)
      : codeErrorCopy({ error: 'setup_code_burned' }, 403)
  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    setBusy(true); setErr(null)
    try {
      const r = await fetch('/api/first-run/verify-setup-code', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token, code: value }),
      })
      const j = await r.json().catch(() => ({}))
      if (r.ok && j.setup_proof) { setValue(''); onProof(j.setup_proof); return }
      if (j.error === 'setup_code_burned' || j.error === 'setup_code_missing') setDead(true)
      setErr(codeErrorCopy(j, r.status))
    } catch {
      setErr('Could not reach this instance.')
    } finally {
      setBusy(false)
    }
  }
  return (
    <>
      <h1 className="text-lg font-semibold">Enter the setup code shown in your terminal</h1>
      <p className="mt-2 text-sm text-neutral-600">
        The emailed link is one half of setup. The other half is the code the installer printed in
        the terminal when it finished, like <code>K7QM-4MX</code>. If you lost it, run{' '}
        <code>sudo neo-setup code</code> on the server.
      </p>
      {dead ? (
        <p role="alert" className="mt-4 text-sm text-red-600">{err || deadCopy}</p>
      ) : (
        <form className="mt-4 space-y-3" onSubmit={submit}>
          <label className={label} htmlFor="setup-code">Setup code</label>
          <input id="setup-code" className={clsx(input, 'font-mono uppercase tracking-widest')}
            autoComplete="one-time-code" autoCapitalize="characters" spellCheck={false}
            inputMode="text" maxLength={12} value={value} autoFocus
            onChange={e => setValue(e.target.value)} aria-describedby={err ? 'setup-code-err' : undefined} />
          {err && <p id="setup-code-err" role="alert" className="text-sm text-red-600">{err}</p>}
          <button type="submit" disabled={busy || value.replace(/[\s-]/g, '').length < 7}
            className="rounded-md bg-echo-deep px-4 py-2 text-sm text-on-echo-deep disabled:opacity-40">
            Continue
          </button>
        </form>
      )}
    </>
  )
}

/** "Email me a new link": the server checks the (expired) token and asks the
 *  root unit to mail a fresh link to the PINNED address only. */
function ResendLink({ token }: { token: string }) {
  const [state, setState] = useState<'idle' | 'busy' | 'sent' | 'error'>('idle')
  const [msg, setMsg] = useState('')
  const go = async () => {
    setState('busy')
    try {
      const r = await fetch('/api/first-run/resend-link', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token }),
      })
      const j = await r.json().catch(() => ({}))
      if (r.ok) {
        setState('sent')
        setMsg(`Sent. Check ${j.masked_email || 'your email'} for a new link. Your setup code stays the same.`)
      } else {
        setState('error')
        setMsg(j.detail || (r.status === 429 ? 'Too many requests. Try again later.' : 'Could not request a new link.'))
      }
    } catch {
      setState('error'); setMsg('Could not reach this instance.')
    }
  }
  return (
    <div className="mt-4">
      <button type="button" disabled={state === 'busy' || state === 'sent'} onClick={go}
        className="rounded-md bg-echo-deep px-4 py-2 text-sm text-on-echo-deep disabled:opacity-40">
        Email me a new link
      </button>
      {msg && <p className={clsx('mt-2 text-sm', state === 'error' ? 'text-red-600' : 'text-neutral-600')}>{msg}</p>}
    </div>
  )
}
