import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { AccentButton } from '../components/ui'
import { TopBar } from '../components/TopBar'
import {
  acceptInvite, clearAiKey, connectSeat, getOnboarding, setAiKey,
  type OnboardingState,
} from '../lib/api'

/**
 * Free personal account onboarding. A personal account has no
 * org paying for it, so before its first turn it connects its OWN AI account
 * (a Claude seat or a provider key) or joins a workspace that invited it.
 */
const PROVIDER_LABEL: Record<string, string> = {
  openai: 'OpenAI', gemini: 'Google Gemini', openrouter: 'OpenRouter', groq: 'Groq',
}

export function OnboardingPage() {
  const [st, setSt] = useState<OnboardingState | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [seat, setSeat] = useState('')
  const [provider, setProvider] = useState('openai')
  const [key, setKey] = useState('')
  const [joined, setJoined] = useState<string | null>(null)

  const load = useCallback((signal?: AbortSignal) =>
    getOnboarding(signal).then(s => { setSt(s); setError(null) })
      .catch(e => { if (!signal?.aborted) setError(e instanceof Error ? e.message : 'Could not load') }), [])
  useEffect(() => { const c = new AbortController(); load(c.signal); return () => c.abort() }, [load])

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true)
    try { await fn(); setError(null); await load() }
    catch (e) { setError(e instanceof Error ? e.message : 'Something went wrong') }
    finally { setBusy(false) }
  }

  const ready = st && (st.state === 'ready_seat' || st.state === 'ready_key' || st.state === 'member')
  const input = 'w-full rounded-lg border border-line bg-surface px-3 py-2 text-[14px] text-ink'
  const card = 'rounded-2xl border border-line bg-surface p-5 shadow-sm'

  return (
    <main className="min-h-app bg-canvas text-ink">
      <TopBar title="Get started" />
      <div className="mx-auto flex max-w-2xl flex-col gap-5 px-4 py-6 sm:px-8">
        <header>
          <h1 className="text-[22px] font-semibold">Welcome to Neo</h1>
          <p className="mt-1 text-[14px] text-ink-muted">
            Your account is free. Neo runs on an AI account you bring, or on a workspace that invited you.
          </p>
        </header>

        {error && <p role="alert" className="rounded-lg bg-red-50 px-3 py-2 text-[13px] text-red-700">{error}</p>}
        {joined && <p role="status" className="rounded-lg bg-emerald-50 px-3 py-2 text-[13px] text-emerald-800">{joined}</p>}

        {st && (
          <p role="status" data-testid="onboarding-state" className="text-[14px]">
            {st.state === 'needs_credential' && 'Connect an AI account to start your first conversation.'}
            {st.state === 'ready_seat' && 'Ready. Your conversations run on your Claude seat.'}
            {st.state === 'ready_key' && `Ready. Your conversations run on your ${st.byok_providers.map(p => PROVIDER_LABEL[p] || p).join(', ')} key.`}
            {st.state === 'member' && 'You are in a workspace. It decides how your conversations are paid.'}
            {ready && <> <Link className="text-accent underline" to="/">Go to Home</Link></>}
          </p>
        )}

        {st?.personal && (
          <section className={card} aria-labelledby="ai-h">
            <h2 id="ai-h" className="text-[16px] font-semibold">Connect your AI account</h2>
            <div className="mt-4">
              <h3 className="text-[14px] font-medium">Claude seat</h3>
              <p className="text-[13px] text-ink-muted">
                {st.seat_connected ? 'Connected.' : 'Paste a token from `claude setup-token`. It uses your own Claude plan.'}
              </p>
              {!st.seat_connected && (
                <div className="mt-2 flex gap-2">
                  <input aria-label="Claude seat token" type="password" className={input} value={seat}
                         onChange={e => setSeat(e.target.value)} autoComplete="off" />
                  <AccentButton disabled={busy || !seat.trim()}
                    onClick={() => run(async () => { await connectSeat(seat.trim()); setSeat('') })}>Connect</AccentButton>
                </div>
              )}
            </div>
            <div className="mt-5">
              <h3 className="text-[14px] font-medium">Or a provider API key</h3>
              {st.byok_providers.length > 0 && (
                <ul className="mt-1 text-[13px]">
                  {st.byok_providers.map(p => (
                    <li key={p} className="flex items-center gap-2">
                      <span>{PROVIDER_LABEL[p] || p} key saved</span>
                      <button className="text-ink-muted underline" disabled={busy}
                              onClick={() => run(() => clearAiKey(p))}>Remove</button>
                    </li>
                  ))}
                </ul>
              )}
              <div className="mt-2 flex flex-col gap-2 sm:flex-row">
                <select aria-label="Provider" className={input + ' sm:w-44'} value={provider}
                        onChange={e => setProvider(e.target.value)}>
                  {st.key_providers.map(p => <option key={p} value={p}>{PROVIDER_LABEL[p] || p}</option>)}
                </select>
                <input aria-label="API key" type="password" className={input} value={key}
                       onChange={e => setKey(e.target.value)} autoComplete="off" />
                <AccentButton disabled={busy || !key.trim()}
                  onClick={() => run(async () => { await setAiKey(provider, key.trim()); setKey('') })}>Save key</AccentButton>
              </div>
              <p className="mt-1 text-[12px] text-ink-muted">Stored encrypted. Usage is billed by that provider to you.</p>
            </div>
          </section>
        )}

        <section className={card} aria-labelledby="ws-h">
          <h2 id="ws-h" className="text-[16px] font-semibold">Join a workspace</h2>
          {st && st.invites.length === 0 && (
            <p className="mt-1 text-[13px] text-ink-muted">No invites for your email or phone yet.</p>
          )}
          <ul className="mt-2 flex flex-col gap-2">
            {st?.invites.map(inv => (
              <li key={inv.id} className="flex items-center justify-between gap-3 rounded-lg border border-line px-3 py-2">
                <span className="text-[13px]">Invited as <b>{inv.role}</b> by {inv.invited_by}</span>
                <AccentButton disabled={busy} onClick={() => run(async () => {
                  const r = await acceptInvite(inv.id); setJoined(`You joined the workspace as ${r.role}.`)
                })}>Accept</AccentButton>
              </li>
            ))}
          </ul>
        </section>
      </div>
    </main>
  )
}

/** Home banner: shown only to a personal account that cannot run a turn yet. */
export function OnboardingBanner() {
  const [st, setSt] = useState<OnboardingState | null>(null)
  useEffect(() => {
    const c = new AbortController()
    getOnboarding(c.signal).then(setSt).catch(() => {})
    return () => c.abort()
  }, [])
  if (!st || !st.personal || (st.state !== 'needs_credential' && st.invites.length === 0)) return null
  return (
    <div role="status" className="mx-auto mt-3 max-w-[90rem] px-4 sm:px-8">
      <div className="rounded-xl border border-line bg-surface px-4 py-3 text-[14px]">
        {st.state === 'needs_credential'
          ? 'Connect your AI account to start using Neo. '
          : 'You have a workspace invite waiting. '}
        <Link className="font-medium text-accent underline" to="/onboarding">Get started</Link>
      </div>
    </div>
  )
}
