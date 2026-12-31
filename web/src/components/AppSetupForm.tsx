import { useState } from 'react'
import { ArrowSquareOut, Copy } from '@phosphor-icons/react'
import { AccentButton } from './ui'
import {
  getSetupManifest, saveSetupCredentials,
  type SetupField, type SetupRow, type SetupSaveResult,
} from '../lib/api'

/** The fields to ask for. A record with keys of its own names each field and
 *  says which are secret; the rest have a client id and secret by name. */
function fieldsOf(row: SetupRow): SetupField[] {
  const recipe = row.recipe
  if (recipe?.fields?.length) return recipe.fields
  if (!recipe?.credential_file) return []
  return recipe.credential_keys.map(k => ({
    key: k, label: k.replace(/_/g, ' '), help: '',
    secret: /secret|password|key|token/i.test(k), is_set: false,
  }))
}

/**
 * Set an app up for the whole org: the steps, the fields, one button that
 * checks with the service and saves. ONE form for the Connect window and the
 * Workspace setup list.
 *
 * Values POST straight to the server and are never shown again: a saved field
 * only says that it is saved. Super-admin only; the server checks that again.
 */
export function AppSetupForm({ row, name = row.display_name, origin, replacing = false, onSaved }: {
  row: SetupRow
  /** What the reader calls the app; the row's own name can be longer. */
  name?: string
  origin: string
  /** Keys are already saved and in use: say what an empty field means. */
  replacing?: boolean
  onSaved: (r: SetupSaveResult) => void
}) {
  const [values, setValues] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const [errors, setErrors] = useState<string[]>([])
  const [notes, setNotes] = useState<string[]>([])
  const [move, setMove] = useState<{ from: string; to: string } | null>(null)
  const [manifest, setManifest] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)

  const recipe = row.recipe
  const fields = fieldsOf(row)
  const typed = fields.some(f => (values[f.key] ?? '').trim())

  const save = async (allowMove = false) => {
    if (busy) return
    setBusy(true); setErrors([]); setNotes([]); setMove(null)
    try {
      const r = await saveSetupCredentials(row.slug, values, allowMove)
      setNotes(r.notes ?? [])
      if (r.ok) {
        setValues({})
        onSaved(r)
      } else {
        setErrors(r.errors?.length ? r.errors : ['Nothing was saved. Try again.'])
        setMove(r.other_workspace ?? null)
      }
    } catch (e) {
      setErrors([e instanceof Error ? e.message : 'Nothing was saved. Try again.'])
    } finally {
      setBusy(false)
    }
  }

  const loadManifest = async () => {
    try {
      const r = await getSetupManifest(row.slug)
      setManifest(typeof r.manifest === 'string' ? r.manifest : JSON.stringify(r.manifest ?? r, null, 2))
    } catch {
      setErrors(['Neo could not load the app settings. Try again.'])
    }
  }

  const steps = (
    <div className="space-y-3">
      {recipe?.steps?.length ? (
        <ol className="ml-4 list-decimal space-y-1.5 text-[13px] leading-snug text-ink-soft">
          {recipe.steps.map((s, i) => <li key={i} className="[overflow-wrap:anywhere]">{s}</li>)}
        </ol>
      ) : null}
      <div className="flex flex-wrap items-center gap-2">
        {recipe?.console_url && (
          <a
            href={recipe.console_url} target="_blank" rel="noopener noreferrer"
            className="inline-flex items-center gap-1 rounded-pill border border-line px-3 py-1.5 text-[12px] font-medium text-ink-soft hover:text-ink"
          >
            Open {name} settings <ArrowSquareOut size={12} weight="bold" />
          </a>
        )}
        {recipe?.manifest && !manifest && (
          <button
            type="button" onClick={loadManifest}
            className="rounded-pill border border-line px-3 py-1.5 text-[12px] font-medium text-ink-soft hover:text-ink"
          >
            Show app manifest
          </button>
        )}
      </div>
      {manifest && (
        <div className="relative">
          <pre className="max-h-52 overflow-auto rounded-card bg-bubble p-2 pr-16 text-[10px] leading-relaxed text-ink-soft">
            {manifest}
          </pre>
          <button
            type="button"
            onClick={() => {
              navigator.clipboard?.writeText(manifest).then(() => {
                setCopied(true)
                setTimeout(() => setCopied(false), 1500)
              }).catch(() => {})
            }}
            className="absolute right-1.5 top-1.5 inline-flex items-center gap-1 rounded-pill bg-paper/90 px-2 py-0.5 text-[10px] font-medium text-ink-soft"
          >
            <Copy size={10} weight="bold" /> {copied ? 'Copied' : 'Copy'}
          </button>
        </div>
      )}
      <p className="text-2xs leading-relaxed text-ink-muted [overflow-wrap:anywhere]">
        This Neo's own address is <code className="rounded bg-bubble px-1">{origin}</code>
      </p>
    </div>
  )

  if (!fields.length) {
    return (
      <div className="space-y-3">
        {steps}
        <p className="text-[12px] leading-snug text-ink-muted">
          This one is set up on the server itself. The steps above cover it.
        </p>
      </div>
    )
  }

  return (
    // data-reload-unsafe: an open credential form must never be auto-reloaded
    // out from under the reader (UpdateToast checks this).
    <form
      className="space-y-4" data-reload-unsafe
      onSubmit={e => { e.preventDefault(); void save() }}
    >
      {replacing ? (
        <details>
          <summary className="cursor-pointer text-[13px] font-medium text-ink-soft">
            Where to get the keys
          </summary>
          <div className="mt-2">{steps}</div>
        </details>
      ) : steps}
      <div className="space-y-3">
        {fields.map(f => (
          <label key={f.key} className="block">
            <span className="flex items-baseline justify-between gap-2 text-[13px] font-medium text-ink">
              <span className="first-letter:uppercase">{f.label}</span>
              {f.is_set && <span className="shrink-0 text-2xs font-normal text-green">Saved</span>}
            </span>
            {f.help && (
              <span className="mt-0.5 block text-2xs leading-snug text-ink-muted">{f.help}</span>
            )}
            <input
              type={f.secret ? 'password' : 'text'}
              name={`setup-${f.key}`}
              value={values[f.key] ?? ''}
              autoComplete={f.secret ? 'new-password' : 'off'}
              autoCapitalize="off"
              spellCheck={false}
              placeholder={f.is_set ? 'Leave empty to keep the saved one' : ''}
              onChange={e => setValues(v => ({ ...v, [f.key]: e.target.value }))}
              className="mt-1 w-full rounded-2xl border border-line bg-canvas px-3.5 py-2.5 text-[13px] text-ink outline-none transition focus:border-blue"
            />
          </label>
        ))}
      </div>
      {errors.length > 0 && (
        <ul role="alert" className="space-y-1 rounded-xl bg-orange-soft px-3 py-2.5 text-[12px] leading-snug text-orange-deep">
          {errors.map((e, i) => <li key={i}>{e}</li>)}
        </ul>
      )}
      {notes.length > 0 && (
        <ul className="space-y-1 text-2xs text-ink-muted">
          {notes.map((n, i) => <li key={i}>{n}</li>)}
        </ul>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <AccentButton type="submit" size="lg" disabled={busy || !typed}>
          {busy ? 'Checking…' : 'Check and save'}
        </AccentButton>
        {move && (
          <button
            type="button" disabled={busy} onClick={() => void save(true)}
            className="rounded-pill border border-line px-4 py-2 text-[13px] font-medium text-ink-soft transition hover:bg-bubble"
          >
            Switch to {move.to} for everyone
          </button>
        )}
      </div>
      <p className="text-2xs leading-snug text-ink-muted">
        Neo checks before it saves and never shows a saved key again.
        {replacing && ' What is saved now stays in use until the new key passes.'}
      </p>
    </form>
  )
}
