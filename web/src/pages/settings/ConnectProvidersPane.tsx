import { useCallback, useState } from 'react'
import clsx from 'clsx'
import { CaretDown, CaretRight, Copy, ShieldCheck } from '@phosphor-icons/react'
import { AccentButton } from '../../components/ui'
import {
  getConnectProvider, listConnectProviders, saveConnectProvider,
  type ProviderSetup, type ProviderSummary,
} from '../../lib/api'
import { providerStatus, setupPayload } from '../../lib/connectSheet'
import { PaneShell, useAdminPane } from './OrgPanes'

/**
 * Settings -> Organization -> Sign-in apps (slice 4).
 *
 * The org admin registers each provider's sign-in app ONCE (Microsoft 365,
 * Google, Slack); after that every member just taps Connect. Vendor words
 * (client ID, tenant) are allowed HERE, on the admin screen, and nowhere on
 * the member's sheet.
 *
 * The secret is write-only: the server never sends it back, so this screen
 * only ever shows whether one is saved. Saving is super admin only on the
 * server; an admin who is not super admin gets the server's refusal in words.
 */

const TONE: Record<string, string> = {
  green: 'bg-green-soft text-green-deep',
  blue: 'bg-blue-soft text-blue-deep',
  orange: 'bg-orange-soft text-orange-deep',
}

/** Branch on the server's status and machine code, never on the message
 *  (ApiError.message is human copy and may change). */
export function errText(e: unknown): string {
  const err = e as { status?: number; code?: string; message?: string } | null
  if (err?.status === 403) return 'Only the super admin can change sign-in apps.'
  if (err?.code === 'invalid_value' || err?.code === 'unknown_field') {
    return 'One of the values does not look right. Check it and try again.'
  }
  return String(err?.message || e)
}

function ProviderSetupForm({ setup, onSaved }: {
  setup: ProviderSetup
  onSaved: (s: ProviderSetup) => void
}) {
  const [edits, setEdits] = useState<Record<string, string>>({})
  const [secret, setSecret] = useState('')
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)

  const save = async () => {
    const body = setupPayload(setup.fields, edits, secret)
    if (!Object.keys(body.values).length && !body.secret) {
      setMsg({ ok: true, text: 'Nothing changed.' })
      return
    }
    setBusy(true); setMsg(null)
    try {
      const s = await saveConnectProvider(setup.id, body)
      setSecret(''); setEdits({})
      onSaved(s)
      setMsg({ ok: true, text: s.ready ? 'Saved. Members can connect now.' : 'Saved. A value is still missing.' })
    } catch (e) {
      setMsg({ ok: false, text: errText(e) })
    } finally { setBusy(false) }
  }

  return (
    <div className="border-t border-line px-4 pb-4 pt-3">
      {setup.setup_steps.length > 0 && (
        <ol className="list-decimal space-y-1 pl-5 text-[13px] leading-snug text-ink-soft">
          {setup.setup_steps.map((st, i) => <li key={i}>{st}</li>)}
        </ol>
      )}
      {setup.redirect_uri && (
        <div className="mt-3 flex items-center gap-2 rounded-xl bg-bubble px-3 py-2">
          <span className="min-w-0 flex-1 truncate font-mono text-[12px] text-ink" title={setup.redirect_uri}>
            {setup.redirect_uri}
          </span>
          <button
            type="button"
            onClick={() => navigator.clipboard?.writeText(setup.redirect_uri).catch(() => {})}
            className="inline-flex shrink-0 items-center gap-1 rounded-pill border border-line px-2 py-0.5 text-2xs text-ink-soft hover:bg-surface"
          >
            <Copy size={11} /> Copy
          </button>
        </div>
      )}
      {setup.console_url && (
        <a href={setup.console_url} target="_blank" rel="noreferrer"
          className="mt-2 inline-block text-[12px] font-medium text-blue hover:underline">
          Open the {setup.display} admin console
        </a>
      )}

      <div className="mt-4 flex flex-col gap-3">
        {setup.fields.map(f => (
          <label key={f.key} className="block">
            <span className="block text-[12px] font-medium text-ink">
              {f.label}{!f.required && <span className="font-normal text-ink-muted"> (optional)</span>}
            </span>
            {f.secret ? (
              <input
                type="password" autoComplete="new-password" value={secret}
                onChange={e => setSecret(e.target.value)}
                placeholder={f.is_set ? 'Saved. Type a new one to replace it.' : 'Paste it here'}
                aria-label={f.label}
                className="mt-1 w-full rounded-xl border border-line bg-canvas px-3 py-2 font-mono text-[13px] text-ink outline-none focus:border-blue"
              />
            ) : (
              <input
                type="text" value={edits[f.key] ?? f.value}
                onChange={e => setEdits(m => ({ ...m, [f.key]: e.target.value }))}
                placeholder={f.default || ''}
                aria-label={f.label}
                className="mt-1 w-full rounded-xl border border-line bg-canvas px-3 py-2 font-mono text-[13px] text-ink outline-none focus:border-blue"
              />
            )}
            {f.help && <span className="mt-1 block text-2xs leading-snug text-ink-muted">{f.help}</span>}
          </label>
        ))}
      </div>

      {setup.permissions.length > 0 && (
        <details className="mt-4 rounded-xl border border-line px-3 py-2">
          <summary className="cursor-pointer text-[12px] font-medium text-ink-soft">
            What members will be asked to allow ({setup.permissions.length})
          </summary>
          <ul className="mt-2 space-y-1 text-[12px] leading-snug text-ink-muted">
            {setup.permissions.map(p => <li key={p.id}>{p.sentence}</li>)}
          </ul>
        </details>
      )}

      <div className="mt-4 flex items-center gap-3">
        <AccentButton disabled={busy} onClick={save}>{busy ? 'Saving…' : 'Save'}</AccentButton>
        {msg && (
          <span role="status" className={clsx('text-[12px]', msg.ok ? 'text-green-deep' : 'text-red-deep')}>
            {msg.text}
          </span>
        )}
      </div>
    </div>
  )
}

export function ConnectProvidersPane() {
  const [providers, setProviders] = useState<ProviderSummary[] | null>(null)
  const [open, setOpen] = useState<string | null>(null)
  const [setup, setSetup] = useState<ProviderSetup | null>(null)
  const fetchData = useCallback(async (signal?: AbortSignal) => {
    const r = await listConnectProviders(signal)
    setProviders(r.providers || [])
  }, [])
  const { role, error, setError } = useAdminPane(fetchData)

  const toggle = async (id: string) => {
    if (open === id) { setOpen(null); setSetup(null); return }
    setOpen(id); setSetup(null)
    try {
      setSetup(await getConnectProvider(id))
    } catch (e) {
      setError(errText(e)); setOpen(null)
    }
  }

  const onSaved = (s: ProviderSetup) => {
    setSetup(s)
    setProviders(ps => (ps || []).map(p => (p.id === s.id
      ? { ...p, configured: s.configured, ready: s.ready, source: s.source } : p)))
  }

  return (
    <PaneShell
      title="Sign-in apps"
      blurb="Set up Microsoft 365, Google and Slack once for the whole workspace. Members then connect with one tap."
      role={role}
      error={error}
    >
      {!providers && !error && <p className="text-[13px] text-ink-muted">Loading…</p>}
      {providers && (
        <ul className="divide-y divide-line rounded-card border border-line" data-testid="provider-list">
          {providers.map(p => {
            const st = providerStatus(p)
            const isOpen = open === p.id
            return (
              <li key={p.id}>
                <button
                  type="button" onClick={() => toggle(p.id)} aria-expanded={isOpen}
                  className="flex w-full items-center gap-3 px-4 py-3 text-left transition hover:bg-bubble"
                >
                  {isOpen ? <CaretDown size={14} className="text-ink-muted" /> : <CaretRight size={14} className="text-ink-muted" />}
                  <span className="flex-1 text-[14px] font-medium text-ink">{p.display}</span>
                  <span className={clsx('rounded-pill px-2 py-0.5 text-2xs font-medium', TONE[st.tone])}>
                    {st.label}
                  </span>
                </button>
                {isOpen && !setup && <p className="px-4 pb-3 text-[12px] text-ink-muted">Loading…</p>}
                {isOpen && setup && <ProviderSetupForm setup={setup} onSaved={onSaved} />}
              </li>
            )
          })}
        </ul>
      )}
      <p className="flex items-center gap-1.5 text-2xs text-ink-muted">
        <ShieldCheck size={13} />
        Secrets go straight to the vault. Neo never shows them again.
      </p>
    </PaneShell>
  )
}
