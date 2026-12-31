/**
 * One vault login, every field: name, username, password, authenticator
 * (seed + live code), sites and notes. Secret fields are masked until the
 * EYE is tapped; the PENCIL edits a field in place (Avery:
 * "open vault entry where you can see all values and edit too,
 * eye pencil icon").
 *
 * Three modes over the same rows:
 *  - existing: an entry already in the vault. The eye reveals over the
 *    /api/vault/{id}/reveal hop; a pencil save PATCHes that one field
 *    (onSaveField). If it is someone else's entry shared with this viewer
 *    (entry.shared), rows are read-only: eye and copy still
 *    work, the pencil is gone.
 *  - new: the browser pane caught a login nobody saved yet. Rows are
 *    prefilled from the capture; the password stays on the server until the
 *    eye asks for it (loadProposed); Create sends the edits (onCommit).
 *  - update: the capture matches an existing entry. Rows that would change
 *    show current vs new, both masked with their own eye; Update existing
 *    sends the edits.
 *
 * Plaintext lives only in this component's state while it is mounted.
 */
import { useEffect, useMemo, useState } from 'react'
import clsx from 'clsx'
import { Check, CheckCircle, CopySimple, Eye, EyeSlash, PencilSimple, X } from '@phosphor-icons/react'
import type { VaultEntry, VaultSecrets } from '../../lib/api'
import { useVaultOtp } from '../../hooks/useVaultOtp'
import { copyLazy } from '../../lib/copyLazy'

export type DetailKey = 'label' | 'username' | 'password' | 'totp_secret' | 'url' | 'note'
export type DetailEdits = Partial<Record<DetailKey, string | null>>
export type Proposed = { password?: string; totp_secret?: string }

const SECRET: ReadonlySet<DetailKey> = new Set(['password', 'totp_secret', 'note'])

const LABELS: Record<DetailKey, string> = {
  label: 'Name',
  username: 'Username',
  password: 'Password',
  totp_secret: 'Authenticator key',
  url: 'Website',
  note: 'Notes',
}

const MASK = '••••••••••'

function hostOf(u: string | undefined): string {
  if (!u) return ''
  try {
    return new URL(u.includes('://') ? u : `https://${u}`).hostname.toLowerCase()
  } catch {
    return ''
  }
}

/** Copy icon; `get` returns the value now, or a promise when it must be revealed. */
function CopyBtn({ label, get }: { label: string; get: () => Promise<string | null> | string | null }) {
  const [ok, setOk] = useState(false)
  return (
    <button type="button" aria-label={`Copy ${label}`} title="Copy"
      onClick={() => {
        copyLazy(get).then(done => {
          if (!done) return
          setOk(true)
          setTimeout(() => setOk(false), 1500)
        }).catch(() => { /* clipboard blocked */ })
      }}
      className="rounded-card p-1 text-ink-soft hover:bg-bubble hover:text-ink">
      {ok ? <CheckCircle size={14} className="text-green" /> : <CopySimple size={14} />}
    </button>
  )
}

function LiveCode({ entryId }: { entryId: string }) {
  const { code, left, error } = useVaultOtp(entryId)
  return (
    <div className="flex items-center gap-2 py-1">
      <span className="w-28 shrink-0 text-[12px] text-ink-muted">Current code</span>
      <span data-testid="detail-otp" className="font-mono text-[14px] font-semibold tracking-[0.12em] text-ink">
        {error ? <span className="text-[12px] font-normal text-red-deep">{error}</span>
          : code ? `${code.replace(/(\d{3})(?=\d)/g, '$1 ')}  ` : '··· ···'}
      </span>
      {code && !error && <span className="text-[11px] tabular-nums text-ink-muted">{left}s</span>}
      {code && !error && <CopyBtn label="current code" get={() => code} />}
    </div>
  )
}

/** One field: value (masked if secret), eye, pencil, inline editor. */
function FieldRow({ k, value, present, secret, onReveal, onCopy, onSave, changed, before, onRevealBefore, multiline, readOnly = false }: {
  k: DetailKey
  value: string | null
  present: boolean
  secret: boolean
  onReveal?: () => Promise<void>
  /** The plaintext to copy: the value now, or a promise that reveals it. */
  onCopy?: () => Promise<string | null> | string | null
  onSave: (v: string) => Promise<void> | void
  changed?: boolean
  before?: { value: string | null; present: boolean }
  onRevealBefore?: () => Promise<void>
  multiline?: boolean
  /** A shared entry: eye + copy only, no pencil. */
  readOnly?: boolean
}) {
  const [shown, setShown] = useState(false)
  const [shownBefore, setShownBefore] = useState(false)
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  const eye = async () => {
    if (!shown && value == null && onReveal) {
      setBusy(true)
      try { await onReveal() } catch (e) { setErr(e instanceof Error ? e.message : 'Could not reveal') } finally { setBusy(false) }
    }
    setShown(s => !s)
  }
  const eyeBefore = async () => {
    if (!shownBefore && before?.value == null && onRevealBefore) await onRevealBefore()
    setShownBefore(s => !s)
  }
  const startEdit = async () => {
    setErr('')
    let v = value
    if (secret && v == null && present && onReveal) {
      setBusy(true)
      try { await onReveal() } catch { /* edit from blank */ } finally { setBusy(false) }
      v = null
    }
    setDraft(v ?? '')
    setEditing(true)
  }
  // When a reveal lands while the editor is open, seed the draft with it.
  useEffect(() => {
    if (editing && value != null && draft === '') setDraft(value)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value])

  const save = async () => {
    setBusy(true)
    setErr('')
    try {
      await onSave(draft)
      setEditing(false)
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Could not save')
    } finally {
      setBusy(false)
    }
  }

  const display = (v: string | null, isPresent: boolean, isShown: boolean) => {
    if (!isPresent && !v) return <span className="text-ink-muted">Not set</span>
    if (secret && !isShown) return MASK
    return v ?? MASK
  }

  return (
    <div data-testid={`detail-row-${k}`} className={clsx('py-1.5', changed && 'rounded-card bg-blue/5 px-1.5 -mx-1.5')}>
      {before && (
        <div className="flex items-center gap-2 text-[12px] text-ink-muted">
          <span className="w-28 shrink-0">{LABELS[k]} now</span>
          <span data-testid={`detail-before-${k}`} className={clsx('min-w-0 flex-1 truncate line-through', secret && 'font-mono')}>
            {display(before.value, before.present, shownBefore)}
          </span>
          {secret && before.present && (
            <button type="button" aria-label={`${shownBefore ? 'Hide' : 'Show'} current ${LABELS[k].toLowerCase()}`}
              onClick={eyeBefore} className="rounded-card p-1 text-ink-soft hover:bg-bubble hover:text-ink">
              {shownBefore ? <EyeSlash size={14} /> : <Eye size={14} />}
            </button>
          )}
        </div>
      )}
      <div className="flex items-center gap-2">
        <span className="w-28 shrink-0 text-[12px] text-ink-muted">
          {before ? `${LABELS[k]} new` : LABELS[k]}
          {changed && !before && <span className="ml-1 text-[10px] font-medium text-blue">changes</span>}
        </span>
        {editing ? (
          <form className="flex min-w-0 flex-1 items-center gap-1" onSubmit={e => { e.preventDefault(); void save() }}>
            {multiline ? (
              <textarea aria-label={`Edit ${LABELS[k]}`} value={draft} rows={3} onChange={e => setDraft(e.target.value)}
                className="min-w-0 flex-1 rounded-card border border-line bg-canvas px-2 py-1 text-[13px] text-ink outline-none focus:border-ink-soft" />
            ) : (
              <input aria-label={`Edit ${LABELS[k]}`} autoFocus value={draft}
                type={secret && !shown ? 'password' : 'text'} autoComplete="off" spellCheck={false}
                onChange={e => setDraft(e.target.value)}
                className={clsx('min-w-0 flex-1 rounded-card border border-line bg-canvas px-2 py-1 text-[13px] text-ink outline-none focus:border-ink-soft', secret && 'font-mono')} />
            )}
            {secret && !multiline && (
              <button type="button" aria-label={shown ? 'Hide' : 'Show'} onClick={() => setShown(s => !s)}
                className="rounded-card p-1 text-ink-soft hover:bg-bubble hover:text-ink">
                {shown ? <EyeSlash size={14} /> : <Eye size={14} />}
              </button>
            )}
            <button type="submit" aria-label={`Save ${LABELS[k]}`} disabled={busy}
              className="rounded-card p-1 text-green hover:bg-bubble"><Check size={14} weight="bold" /></button>
            <button type="button" aria-label="Cancel edit" onClick={() => { setEditing(false); setErr('') }}
              className="rounded-card p-1 text-ink-soft hover:bg-bubble"><X size={14} /></button>
          </form>
        ) : (
          <>
            <span data-testid={`detail-value-${k}`}
              className={clsx('min-w-0 flex-1 truncate text-[13px] text-ink', secret && k !== 'note' && 'font-mono tracking-tight')}>
              {display(value, present, shown)}
            </span>
            {secret && present && (
              <button type="button" aria-label={`${shown ? 'Hide' : 'Show'} ${LABELS[k].toLowerCase()}`} title={shown ? 'Hide' : 'Show'}
                onClick={eye} disabled={busy} className="rounded-card p-1 text-ink-soft hover:bg-bubble hover:text-ink">
                {shown ? <EyeSlash size={14} /> : <Eye size={14} />}
              </button>
            )}
            {present && onCopy && <CopyBtn label={LABELS[k].toLowerCase()} get={onCopy} />}
            {!readOnly && (
              <button type="button" aria-label={`Edit ${LABELS[k].toLowerCase()}`} title="Edit" onClick={startEdit} disabled={busy}
                className="rounded-card p-1 text-ink-soft hover:bg-bubble hover:text-ink">
                <PencilSimple size={14} />
              </button>
            )}
          </>
        )}
      </div>
      {err && <p className="pl-[7.5rem] text-[11px] text-red-deep">{err}</p>}
    </div>
  )
}

export type VaultEntryDetailProps = {
  mode: 'existing' | 'new' | 'update'
  /** The stored (redacted) entry: existing + update modes. */
  entry?: VaultEntry | null
  /** What the capture would write (non-secret parts): new + update modes. */
  proposed?: { label?: string; username?: string; host?: string; hasPassword?: boolean; hasTotp?: boolean }
  /** Fetch the stored entry's plaintext (owner-only reveal). */
  loadStored?: () => Promise<VaultSecrets>
  /** Fetch the pending capture's plaintext from the server (pane socket). */
  loadProposed?: () => Promise<Proposed>
  /** existing mode: persist one field now. '' on a secret = clear (null). */
  onSaveField?: (patch: DetailEdits) => Promise<void>
  /** new / update mode: write the capture with these edits. */
  onCommit?: (edits: DetailEdits) => void
  onClose: () => void
  /** Inside a list row that already shows the name: no header, no frame. */
  embedded?: boolean
}

export function VaultEntryDetail({ mode, entry, proposed, loadStored, loadProposed, onSaveField, onCommit, onClose, embedded = false }: VaultEntryDetailProps) {
  const [stored, setStored] = useState<VaultSecrets | null>(null)
  const [pending, setPending] = useState<Proposed | null>(null)
  const [edits, setEdits] = useState<DetailEdits>({})
  // Forget every plaintext when the view closes.
  useEffect(() => () => { setStored(null); setPending(null) }, [])

  const fetchStored = async (): Promise<VaultSecrets | null> => {
    if (stored) return stored
    if (!loadStored) return null
    const s = await loadStored()
    setStored(s)
    return s
  }
  const fetchProposed = async (): Promise<Proposed | null> => {
    if (pending) return pending
    if (!loadProposed) return null
    const p = await loadProposed()
    setPending(p)
    return p
  }
  const revealStored = async () => { await fetchStored() }
  const revealProposed = async () => { await fetchProposed() }

  const sites = useMemo(() => {
    const out: string[] = []
    for (const u of [entry?.url || '', ...(entry?.urls || [])]) {
      const h = hostOf(u)
      if (h && !out.includes(h)) out.push(h)
    }
    return out
  }, [entry])
  const addsSite = mode !== 'existing' && !!proposed?.host && !sites.includes(proposed.host)

  const persist = async (k: DetailKey, v: string) => {
    if (mode === 'existing') {
      const val = SECRET.has(k) && v === '' ? null : v
      await onSaveField?.({ [k]: val })
      if (SECRET.has(k)) setStored(s => (s ? { ...s, [k]: v } : s))
    } else {
      setEdits(e => ({ ...e, [k]: v }))
    }
  }

  // Effective value of a field: an edit, else the capture, else the stored.
  const eff = (k: DetailKey): string | null => {
    if (edits[k] != null) return edits[k] as string
    if (mode !== 'existing') {
      if (k === 'label') return proposed?.label ?? (mode === 'update' ? entry?.label ?? '' : proposed?.host ?? '')
      if (k === 'username') return proposed?.username ?? ''
      if (k === 'url') return mode === 'new' ? (proposed?.host ? `https://${proposed.host}` : '') : entry?.url ?? ''
      if (k === 'password') return pending?.password ?? null
      if (k === 'totp_secret') return pending?.totp_secret ?? (mode === 'update' ? stored?.totp_secret ?? null : null)
      if (k === 'note') return mode === 'update' ? stored?.note ?? null : ''
    }
    if (k === 'label') return entry?.label ?? ''
    if (k === 'username') return entry?.username ?? ''
    if (k === 'url') return entry?.url ?? ''
    return (stored as Record<string, unknown> | null)?.[k] as string ?? null
  }
  const present = (k: DetailKey): boolean => {
    if (edits[k] != null) return edits[k] !== ''
    if (k === 'password') return mode === 'existing' ? !!entry?.has_password : !!proposed?.hasPassword || (mode === 'update' && !!entry?.has_password)
    if (k === 'totp_secret') return !!entry?.has_totp || (mode !== 'existing' && !!proposed?.hasTotp)
    if (k === 'note') return !!entry?.has_note
    return !!eff(k)
  }
  const revealFor = (k: DetailKey) => {
    if (mode === 'existing') return revealStored
    if (k === 'password') return revealProposed
    if (k === 'totp_secret') return proposed?.hasTotp ? revealProposed : revealStored
    return revealStored
  }

  // Copy: the effective value when we already hold it, else reveal and read
  // the same source the eye would (so copy never needs the eye first).
  const copyFor = (k: DetailKey) => (): Promise<string | null> | string | null => {
    const now = eff(k)
    if (now != null && now !== '') return now
    if (!SECRET.has(k)) return null
    const viaProposed = mode !== 'existing' && (k === 'password' || (k === 'totp_secret' && !!proposed?.hasTotp))
    const src: Promise<Record<string, unknown> | null> = viaProposed ? fetchProposed() : fetchStored()
    return src.then(o => (o?.[k] as string | undefined) ?? null)
  }

  const usernameChanges = mode === 'update' && (eff('username') || '').toLowerCase() !== (entry?.username || '').toLowerCase()
  const labelChanges = mode === 'update' && edits.label != null && edits.label !== entry?.label

  const keys: DetailKey[] = ['label', 'username', 'password', 'totp_secret', 'url', 'note']
  // Someone else's entry shared with this viewer: read-only.
  const readOnly = mode === 'existing' && !!entry?.shared
  const title = mode === 'existing' ? entry?.label || 'Vault entry'
    : mode === 'update' ? `Update ${entry?.label || proposed?.host || 'entry'}`
      : `New login for ${proposed?.host || 'this site'}`

  return (
    <section role={embedded ? undefined : 'dialog'} aria-label="Vault entry" data-testid="vault-entry-detail"
      className={embedded ? 'text-ink' : 'mb-1.5 rounded-card border border-line bg-paper px-3 py-2 text-ink'}>
      <header className={clsx('mb-1 flex items-center gap-2', embedded && 'hidden')}>
        <p className="min-w-0 flex-1 truncate text-[13px] font-medium">{title}</p>
        <button type="button" aria-label="Close details" onClick={onClose} className="rounded-card p-1 text-ink-soft hover:bg-bubble hover:text-ink">
          <X size={14} />
        </button>
      </header>
      {readOnly && (
        <p data-testid="detail-shared-by" className="mb-1 text-[11px] text-ink-muted">
          Shared by {entry?.shared_by || 'its owner'}. You can see and copy it; only they can change it.
        </p>
      )}
      {mode === 'update' && (
        <p className="mb-1 text-[11px] text-ink-muted">Highlighted rows change when you update. Everything else stays as stored.</p>
      )}
      {keys.map(k => {
        const isPw = k === 'password'
        const showBefore = mode === 'update' && ((isPw && !!entry?.has_password && edits.password !== '') || (k === 'username' && usernameChanges))
        return (
          <FieldRow
            key={k}
            k={k}
            value={eff(k)}
            present={present(k)}
            secret={SECRET.has(k)}
            multiline={k === 'note'}
            onReveal={revealFor(k)}
            onCopy={copyFor(k)}
            onSave={v => persist(k, v)}
            changed={(mode === 'update' && (isPw || (k === 'username' && usernameChanges) || (k === 'label' && labelChanges)
              || (edits[k] != null && k !== 'label' && k !== 'username'))) || undefined}
            before={showBefore ? {
              value: isPw ? stored?.password ?? null : entry?.username ?? '',
              present: isPw ? !!entry?.has_password : true,
            } : undefined}
            onRevealBefore={isPw ? revealStored : undefined}
            readOnly={readOnly}
          />
        )
      })}
      {mode === 'existing' && entry?.has_totp && <LiveCode entryId={String(entry.id)} />}
      <div className="py-1.5 text-[12px]">
        <span className="text-ink-muted">Sites </span>
        <span data-testid="detail-sites" className="text-ink">
          {[...sites, ...(addsSite ? [`${proposed?.host} (adds)`] : [])].join(', ') || 'None'}
        </span>
      </div>
      {mode !== 'existing' && (
        <div className="mt-1 flex items-center gap-1.5">
          <button type="button" data-testid="detail-commit"
            className="rounded-pill bg-blue px-2.5 py-0.5 text-2xs font-medium text-on-blue hover:opacity-90"
            onClick={() => onCommit?.(edits)}>
            {mode === 'update' ? 'Update existing' : 'Create'}
          </button>
          <button type="button" onClick={onClose} className="rounded-pill border border-line px-2.5 py-0.5 text-2xs hover:bg-bubble">
            Back
          </button>
        </div>
      )}
    </section>
  )
}
