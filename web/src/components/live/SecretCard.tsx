import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { LockKey, ShieldCheck, EyeSlash } from '@phosphor-icons/react'
import type { SecretMeta, SecretField } from '../../lib/api'
import { submitSecret } from '../../lib/api'
import { AccentButton } from '../ui'

/** Where Save writes, in words, and what the card adds by itself: Neo wrote the card, so
 *  the person has to be able to see both before typing a key into it. */
function whereItGoes(m: SecretMeta, fields: SecretField[]): { place: string; extra: [string, string][] } {
  const t = m.target ?? {}
  const text = (v: unknown) => (typeof v === 'string' ? v : JSON.stringify(v) ?? '')
  const base = t.base && typeof t.base === 'object' ? Object.entries(t.base) : []
  if (t.kind === 'vault') return { place: `the vault, as “${text(t.system_secret || t.label || '')}”`, extra: [] }
  if (t.kind === 'env') return { place: `Neo's settings file, as ${fields.map(f => f.key).join(', ')}`, extra: [] }
  return { place: `the credentials file ${text(t.file ?? '')}`, extra: base.map(([k, v]) => [k, text(v)]) }
}

/**
 * Inline vault card. Neo emits a [SECRET_CARD] when it needs the owner to supply a
 * credential (an OAuth client id/secret, an API key, a login) that the model
 * must NOT see. the owner types the value HERE; on Save it POSTs straight to the
 * backend writer, which lands it on disk (a creds file, the vault, or an env).
 * The value never travels back through the model — that's the whole point.
 */
export function SecretCard({
  taskNumber,
  meta,
  confirmed,
}: {
  taskNumber: number | string
  meta?: SecretMeta
  confirmed?: boolean
}) {
  const m = meta ?? {}
  const cardId = String(m.card_id ?? '')
  const fields: SecretField[] = Array.isArray(m.fields) ? m.fields : []

  const [values, setValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(fields.map(f => [f.key, f.secret ? '' : f.default ?? ''])),
  )
  const [saved, setSaved] = useState<boolean>(!!confirmed)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>('')
  // Sync when fresh server data lands AFTER a stale-cache mount: the useState
  // initializer runs once, so a card cached pre-submit rendered the empty
  // input again even though the server said confirmed (same class as the
  // sent-draft flag fix). Server truth only ever flips this ON.
  useEffect(() => {
    if (confirmed) setSaved(true)
  }, [confirmed])

  async function onSave() {
    setBusy(true)
    setError('')
    try {
      const res = await submitSecret(taskNumber, cardId, values)
      if (res?.ok) {
        setSaved(true)
        setValues({}) // drop the plaintext from component state immediately
      } else {
        setError(res?.field ? `${res.field}: ${res.error}` : res?.error || 'Could not save.')
      }
    } catch {
      setError('Could not save — try again.')
    } finally {
      setBusy(false)
    }
  }

  if (saved) {
    return (
      <div className="px-4 sm:px-8">
        <article
          aria-label={`${m.title || 'Credential'} saved`}
          className="thread-card ml-12 max-w-[34rem] overflow-hidden rounded-card border border-green/40 bg-green/[0.08] shadow-soft"
        >
          <div className="flex items-center gap-3 px-4 py-3">
            <span className="shrink-0 text-green">
              <ShieldCheck size={20} weight="fill" />
            </span>
            <p className="min-w-0 flex-1 text-[14px] font-medium text-ink">
              {m.title || 'Credential'} saved
              <span className="font-normal text-ink-soft"> · Neo never saw the value</span>
            </p>
          </div>
          {/* Saved is not a dead end: jump to the full
              integration card, or rotate the key in place — the saved chip
              above stays either way. */}
          <div className="flex items-center gap-2 border-t border-line px-4 py-2">
            <Link
              to="/integrations"
              className="rounded-pill bg-bubble px-3 py-1 text-2xs font-medium text-ink-soft transition-colors hover:text-ink"
            >
              View integration →
            </Link>
            <button
              type="button"
              onClick={() => setSaved(false)}
              className="rounded-pill bg-bubble px-3 py-1 text-2xs font-medium text-ink-soft transition-colors hover:text-ink"
            >
              Update key
            </button>
          </div>
        </article>
      </div>
    )
  }

  const { place, extra } = whereItGoes(m, fields)
  const missingRequired = fields.some(f => !f.optional && !(values[f.key] || '').trim())

  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label={m.title || 'Enter a credential'}
        className="thread-card ml-12 max-w-[34rem] overflow-hidden rounded-card border border-blue/40 bg-blue/[0.06] shadow-soft"
      >
        <div className="flex items-start gap-3 px-4 py-3">
          <span className="mt-0.5 shrink-0 text-blue">
            <LockKey size={20} weight="fill" />
          </span>
          <div className="min-w-0 flex-1">
            <p className="text-[14px] font-medium text-ink">{m.title || 'Enter a credential'}</p>
            {m.reason && <p className="mt-0.5 text-2xs text-ink-soft">{m.reason}</p>}
          </div>
        </div>

        {/* data-reload-unsafe: secrets get typed here, so never let
            UpdateToast auto-reload this card away (see UpdateToast). */}
        <div className="space-y-2.5 px-4 pb-1" data-reload-unsafe>
          {fields.map(f => (
            <label key={f.key} className="block">
              <span className="mb-1 block text-2xs font-medium text-ink-muted">
                {f.label || f.key}
                {f.label && f.label !== f.key && <code className="ml-1 font-normal text-ink-soft">{f.key}</code>}
                {f.optional && <span className="font-normal text-ink-soft"> (optional)</span>}
              </span>
              <input
                type={f.secret ? 'password' : 'text'}
                autoComplete="off"
                spellCheck={false}
                placeholder={f.placeholder || ''}
                value={values[f.key] ?? ''}
                onChange={e => setValues(v => ({ ...v, [f.key]: e.target.value }))}
                className="w-full rounded-lg border border-ink/15 bg-paper px-3 py-2 text-[14px] text-ink outline-none focus:border-blue focus:ring-2 focus:ring-blue/30"
              />
            </label>
          ))}
        </div>

        <div className="space-y-0.5 break-words px-4 pt-2 text-[11px] text-ink-soft">
          <p>Goes into {place}</p>
          {extra.map(([k, v]) => <p key={k}>Also saved: {k} = {v}</p>)}
        </div>
        <p className="flex items-center gap-1.5 px-4 pt-2 text-[11px] text-ink-soft">
          <EyeSlash size={13} weight="bold" />
          Sent straight to disk. Neo can't read what you type here.
        </p>

        {error && <p className="px-4 pt-1 text-2xs text-red">{error}</p>}

        <div className="flex items-center justify-end gap-2 border-t border-blue/25 bg-canvas/40 px-3 py-2">
          <AccentButton weight="medium" uppercase className="focus:outline-none focus-visible:ring-2 focus-visible:ring-blue focus-visible:ring-offset-2 focus-visible:ring-offset-paper" disabled={busy || missingRequired}
            onClick={onSave}>
            <LockKey size={14} weight="bold" />
            {busy ? 'Saving…' : 'Save securely'}
          </AccentButton>
        </div>
      </article>
    </div>
  )
}
