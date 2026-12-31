import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import clsx from 'clsx'
import { useNavigate, useParams } from 'react-router-dom'
import { AccentButton } from '../../components/ui'
import {
  ArrowsClockwise,
  CheckCircle,
  CopySimple,
  CreditCard,
  LinkSimple,
  Eye,
  EyeSlash,
  Key,
  LockSimple,
  MagnifyingGlass,
  Notepad,
  PencilSimple,
  Plus,
  PushPin,
  PushPinSlash,
  Trash,
  UsersThree,
} from '@phosphor-icons/react'
import { useRefreshHandler } from '../../lib/refresh'
import {
  listVault,
  createVaultEntry,
  updateVaultEntry,
  deleteVaultEntry,
  revealVaultEntry,
  getSettings,
  updateSettings,
  type VaultEntry,
  type VaultEntryPatch,
  type VaultKind,
  type VaultSecrets,
} from '../../lib/api'
import { cleanPins, pinId, togglePin } from '../../lib/appPins'
import { VaultEntryDetail } from '../../components/vault/VaultEntryDetail'
import { VaultShareControl } from '../../components/vault/VaultShareControl'
import { copyLazy } from '../../lib/copyLazy'

const APP_BASE = (import.meta.env.BASE_URL || '/').replace(/\/$/, '')

/** The absolute deep link to one entry — opens it (and only for its owner:
 *  the list is owner-scoped, so anyone else sees "not in your vault"). */
export function vaultEntryUrl(id: string): string {
  return `${window.location.origin}${APP_BASE}/settings/vault/${encodeURIComponent(id)}`
}

/**
 * Settings → Vault: the password-manager UI over Neo's encrypted credential
 * store ("full password manager capabilities, like
 * Bitwarden"). Browse / search / add / edit / remove logins, cards and secure
 * notes — always scoped to YOUR OWN entries (the API enforces it).
 *
 * Secrets stay masked until the eye is tapped: reveal fetches the plaintext
 * from the server straight into this browser (never cached, never through the
 * model) and the component drops it again the moment the row closes.
 */

const KIND_META: Record<VaultKind, { label: string; plural: string }> = {
  login: { label: 'Login', plural: 'Logins' },
  card: { label: 'Card', plural: 'Cards' },
  note: { label: 'Secure note', plural: 'Secure notes' },
}

function KindIcon({ kind, size = 18 }: { kind: VaultKind; size?: number }) {
  if (kind === 'card') return <CreditCard size={size} weight="duotone" />
  if (kind === 'note') return <Notepad size={size} weight="duotone" />
  return <Key size={size} weight="duotone" />
}

function relTime(epoch: number | null | undefined): string {
  if (!epoch) return ''
  const secs = Math.floor(Date.now() / 1000) - epoch
  if (secs < 60) return 'just now'
  const mins = Math.floor(secs / 60)
  if (mins < 60) return `${mins}m ago`
  const hrs = Math.floor(mins / 60)
  if (hrs < 24) return `${hrs}h ago`
  const days = Math.floor(hrs / 24)
  if (days < 30) return `${days}d ago`
  const months = Math.floor(days / 30)
  if (months < 12) return `${months}mo ago`
  return `${Math.floor(months / 12)}y ago`
}

function subtitleOf(e: VaultEntry): string {
  if (e.kind === 'login') return e.username || e.url || ''
  if (e.kind === 'card') {
    const bits = [e.brand, e.last4 ? `•••• ${e.last4}` : '']
    return bits.filter(Boolean).join(' ')
  }
  return e.url || 'Secure note'
}

/** Bitwarden-style generator: unambiguous charset, crypto randomness. */
function generatePassword(length = 20, symbols = true): string {
  const letters = 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ'
  const digits = '23456789'
  const special = '!@#$%^&*-_=+?'
  const pool = letters + digits + (symbols ? special : '')
  const buf = new Uint32Array(length)
  crypto.getRandomValues(buf)
  return Array.from(buf, n => pool[n % pool.length]).join('')
}

/** Copy button for a possibly-lazy value: `resolve` fetches/returns the
 *  plaintext (awaiting the reveal if needed), then it goes to the clipboard. */
function CopyButton({ resolve }: { resolve: () => Promise<string | null> }) {
  const [ok, setOk] = useState(false)
  return (
    <button
      type="button"
      title="Copy"
      onClick={() => {
        // copyLazy hands Safari the pending reveal inside the tap itself.
        copyLazy(resolve).then(done => {
          if (!done) return
          setOk(true)
          setTimeout(() => setOk(false), 1500)
        }).catch(() => { /* clipboard blocked — nothing sane to do */ })
      }}
      className="rounded-card p-1.5 text-ink-soft transition-colors hover:bg-bubble hover:text-ink"
    >
      {ok ? <CheckCircle size={15} className="text-green" /> : <CopySimple size={15} />}
    </button>
  )
}

/** One masked value row with reveal-eye + copy. `value` is null until the
 *  parent fetched the reveal; the eye (or copy) triggers that fetch lazily. */
function SecretRow({ label, value, present, onNeedReveal, mono = true }: {
  label: string
  value: string | null
  present: boolean
  onNeedReveal: () => Promise<string | null>
  mono?: boolean
}) {
  const [shown, setShown] = useState(false)
  const [busy, setBusy] = useState(false)

  if (!present) return null

  const toggle = async () => {
    if (!shown && value == null) {
      setBusy(true)
      try { await onNeedReveal() } finally { setBusy(false) }
    }
    setShown(s => !s)
  }

  return (
    <div className="flex items-center gap-2 py-1.5">
      <span className="w-28 shrink-0 text-[12px] text-ink-muted">{label}</span>
      <span
        className={clsx(
          'min-w-0 flex-1 truncate text-[13px] text-ink',
          mono && 'font-mono tracking-tight',
        )}
      >
        {shown && value != null ? value : '••••••••••'}
      </span>
      <button
        type="button"
        onClick={toggle}
        disabled={busy}
        title={shown ? 'Hide' : 'Show'}
        className="rounded-card p-1.5 text-ink-soft transition-colors hover:bg-bubble hover:text-ink"
      >
        {shown ? <EyeSlash size={15} /> : <Eye size={15} />}
      </button>
      <CopyButton resolve={() => (value != null ? Promise.resolve(value) : onNeedReveal())} />
    </div>
  )
}

function PlainRow({ label, value, mono = false }: {
  label: string
  value: string | undefined
  mono?: boolean
}) {
  if (!value) return null
  return (
    <div className="flex items-center gap-2 py-1.5">
      <span className="w-28 shrink-0 text-[12px] text-ink-muted">{label}</span>
      <span className={clsx('min-w-0 flex-1 truncate text-[13px] text-ink', mono && 'font-mono')}>
        {value}
      </span>
      <CopyButton resolve={() => Promise.resolve(value)} />
    </div>
  )
}

type EditorState = {
  mode: 'new' | 'edit'
  kind: VaultKind
  id?: string
  values: Record<string, string>
}

const EMPTY_VALUES: Record<VaultKind, Record<string, string>> = {
  login: { label: '', url: '', username: '', password: '', totp_secret: '' },
  card: {
    label: '', cardholder: '', card_number: '', brand: '',
    exp_month: '', exp_year: '', cvv: '', billing_zip: '',
  },
  note: { label: '', url: '', note: '' },
}

/** Field metadata for the editor, per kind. */
const EDITOR_FIELDS: Record<VaultKind, Array<{
  key: string; label: string; secret?: boolean; placeholder?: string
  wide?: boolean; textarea?: boolean; generator?: boolean
}>> = {
  login: [
    { key: 'label', label: 'Name', placeholder: 'GitHub — work', wide: true },
    { key: 'url', label: 'Website', placeholder: 'https://github.com/login', wide: true },
    { key: 'username', label: 'Username' },
    { key: 'password', label: 'Password', secret: true, generator: true },
    { key: 'totp_secret', label: 'TOTP secret (optional)', secret: true },
  ],
  card: [
    { key: 'label', label: 'Name', placeholder: 'Company Visa', wide: true },
    { key: 'cardholder', label: 'Cardholder' },
    { key: 'card_number', label: 'Card number', secret: true },
    { key: 'brand', label: 'Brand (visa/mc/amex)' },
    { key: 'exp_month', label: 'Exp month (MM)' },
    { key: 'exp_year', label: 'Exp year (YYYY)' },
    { key: 'cvv', label: 'CVV', secret: true },
    { key: 'billing_zip', label: 'Billing ZIP' },
  ],
  note: [
    { key: 'label', label: 'Name', placeholder: 'Wi-Fi at the office', wide: true },
    { key: 'url', label: 'Related link (optional)', wide: true },
    { key: 'note', label: 'Note', secret: true, textarea: true, wide: true },
  ],
}

export function VaultPane() {
  const [provisioned, setProvisioned] = useState(true)
  const [setupCommand, setSetupCommand] = useState('')
  const [entries, setEntries] = useState<VaultEntry[]>([])
  const [loaded, setLoaded] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [query, setQuery] = useState('')
  const [kindFilter, setKindFilter] = useState<VaultKind | 'all'>('all')
  const [openId, setOpenId] = useState<string | null>(null)
  const [revealed, setRevealed] = useState<Record<string, VaultSecrets>>({})
  const [editor, setEditor] = useState<EditorState | null>(null)
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null)
  // The entry whose Share panel is open (owner-only).
  const [sharingId, setSharingId] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  // Deep link (/settings/vault/:entryId): the URL IS the open
  // row, so the address bar is always a link back to what's on screen.
  const { entryId } = useParams<{ entryId?: string }>()
  const navigate = useNavigate()
  const [missing, setMissing] = useState<string | null>(null)
  const scrolledFor = useRef<string | null>(null)
  const [pins, setPins] = useState<string[] | null>(null)
  const pinsRef = useRef<string[]>([])
  const [linkCopied, setLinkCopied] = useState<string | null>(null)

  const load = useCallback((signal?: AbortSignal) => {
    return listVault(signal)
      .then(r => {
        setProvisioned(r.provisioned)
        setSetupCommand(r.setup_command ?? '')
        setEntries(r.entries)
        setError(null)
        setLoaded(true)
      })
      .catch(e => {
        if (signal?.aborted) return
        setError(e instanceof Error ? e.message : 'Failed to load the vault')
        setLoaded(true)
      })
  }, [])

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal)
    return () => ctrl.abort()
  }, [load])
  useRefreshHandler(() => load())

  useEffect(() => {
    const ctrl = new AbortController()
    getSettings(ctrl.signal)
      .then(r => { const p = cleanPins(r.settings.pinned_apps); pinsRef.current = p; setPins(p) })
      .catch(() => {})
    return () => ctrl.abort()
  }, [])

  // URL -> open row. A link to an entry that isn't yours (or is gone) says so
  // instead of silently showing the list.
  useEffect(() => {
    if (!loaded) return
    if (!entryId) { setOpenId(null); setMissing(null); return }
    const hit = entries.find(e => String(e.id) === entryId)
    if (!hit) { setOpenId(null); setMissing(entryId); return }
    setMissing(null)
    setOpenId(entryId)
    if (scrolledFor.current !== entryId) {
      scrolledFor.current = entryId
      // Clear filters so the linked row is actually in the list.
      setQuery('')
      setKindFilter('all')
      requestAnimationFrame(() =>
        document.getElementById(`vault-entry-${entryId}`)?.scrollIntoView({ block: 'center', behavior: 'smooth' }))
    }
  }, [entryId, entries, loaded])

  const openRow = (id: string) => {
    scrolledFor.current = id // tapped in the list: it's already on screen
    setOpenId(id)
    navigate(`/settings/vault/${encodeURIComponent(id)}`, { replace: true })
  }

  const isPinned = (id: string) => (pins ?? []).includes(pinId('vault', id))
  const togglePinned = (id: string) => {
    const prev = pinsRef.current
    const next = togglePin(prev, pinId('vault', id))
    pinsRef.current = next
    setPins(next)
    updateSettings({ pinned_apps: next })
      .then(r => { if (pinsRef.current === next) { const p = cleanPins(r.settings.pinned_apps); pinsRef.current = p; setPins(p) } })
      .catch(() => { if (pinsRef.current === next) { pinsRef.current = prev; setPins(prev) } })
  }
  const copyLink = (id: string) => {
    void navigator.clipboard?.writeText(vaultEntryUrl(id)).then(() => {
      setLinkCopied(id)
      window.setTimeout(() => setLinkCopied(cur => (cur === id ? null : cur)), 1500)
    })
  }

  // Drop plaintext the moment its row closes — revealed secrets live exactly
  // as long as they are on screen, nowhere else.
  const closeRow = (id: string) => {
    setOpenId(cur => (cur === id ? null : cur))
    setRevealed(prev => {
      if (!(id in prev)) return prev
      const next = { ...prev }
      delete next[id]
      return next
    })
    setConfirmDelete(null)
    if (entryId === id) navigate('/settings/vault', { replace: true })
  }

  const reveal = async (id: string): Promise<VaultSecrets> => {
    const cached = revealed[id]
    if (cached) return cached
    const r = await revealVaultEntry(id)
    setRevealed(prev => ({ ...prev, [id]: r.entry }))
    return r.entry
  }

  const visible = useMemo(() => {
    const q = query.trim().toLowerCase()
    // Neo names entries by number ("vault 32") in chat, so a number typed
    // here — bare or as "#32" — finds that entry.
    const num = /^#?\d+$/.test(q) ? q.replace(/^#/, '') : ''
    return entries
      .filter(e => kindFilter === 'all' || e.kind === kindFilter)
      .filter(e => !q || (num !== '' && String(e.id) === num)
        || [e.label, e.username, e.url, e.brand, e.last4, e.cardholder]
          .some(v => (v || '').toLowerCase().includes(q)))
      .sort((a, b) => {
        // The entry whose number was typed leads the list.
        if (num !== '') {
          const ah = String(a.id) === num, bh = String(b.id) === num
          if (ah !== bh) return ah ? -1 : 1
        }
        return (a.label || '').localeCompare(b.label || '')
      })
  }, [entries, query, kindFilter])

  const startNew = (kind: VaultKind) =>
    setEditor({ mode: 'new', kind, values: { ...EMPTY_VALUES[kind] } })

  const startEdit = async (e: VaultEntry) => {
    // Prefill with CURRENT values (including secrets) so editing doesn't
    // silently blank anything: fetch the reveal once, straight into the form.
    try {
      const full = await reveal(e.id)
      const values: Record<string, string> = {}
      for (const f of EDITOR_FIELDS[e.kind]) {
        values[f.key] = String((full as Record<string, unknown>)[f.key] ?? '')
      }
      setEditor({ mode: 'edit', kind: e.kind, id: e.id, values })
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not open the entry')
    }
  }

  const saveEditor = async () => {
    if (!editor) return
    setSaving(true)
    try {
      // The edit form is PREFILLED with current plaintext, so an emptied
      // secret field there is a deliberate clear → send explicit null (the
      // server treats '' as "form left blank, keep what's stored").
      const SECRETS = new Set(['password', 'totp_secret', 'card_number', 'cvv', 'note'])
      const patch: VaultEntryPatch = {}
      for (const [k, v] of Object.entries(editor.values)) {
        (patch as Record<string, string | null>)[k] =
          editor.mode === 'edit' && SECRETS.has(k) && v === '' ? null : v
      }
      if (editor.mode === 'new') {
        await createVaultEntry(editor.kind, patch)
      } else if (editor.id) {
        await updateVaultEntry(editor.id, patch)
        setRevealed(prev => {
          const next = { ...prev }
          delete next[editor.id as string]
          return next
        })
      }
      setEditor(null)
      await load()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not save')
    } finally {
      setSaving(false)
    }
  }

  const doDelete = async (id: string) => {
    try {
      await deleteVaultEntry(id)
      closeRow(id)
      await load()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not delete')
    }
  }

  return (
    <div className="max-w-[46rem]">
      <header className="mb-5">
        <h2 className="text-[17px] font-medium text-ink">Vault</h2>
        <p className="mt-1 text-[13px] text-ink-muted">
          Your logins, cards and secure notes — encrypted at rest, visible only
          to you. Neo's automations can type these into sites without ever
          reading them aloud.
        </p>
      </header>

      {error && (
        <p className="mb-4 rounded-card border border-red/30 bg-red-soft/40 px-4 py-2 text-[13px] text-red-deep">
          {error}
        </p>
      )}

      {missing && (
        <p className="mb-4 rounded-card border border-line bg-paper px-4 py-2 text-[13px] text-ink-soft">
          That link points to a vault entry that isn't in your vault. It may have been deleted, or it belongs to someone else.
        </p>
      )}

      {loaded && !provisioned && (
        <div className="rounded-card border border-line bg-paper px-5 py-8 text-center">
          <LockSimple size={30} weight="duotone" className="mx-auto text-ink-muted" />
          <p className="mt-3 text-[15px] font-medium text-ink">The vault is off</p>
          <p className="mx-auto mt-1 max-w-[26rem] text-[13px] text-ink-muted">
            It is turned on once, on the server itself. The person who runs your
            server types this there, then you reload this page.
          </p>
          {setupCommand && (
            <p className="mt-3">
              <code className="inline-block max-w-full rounded bg-bubble px-2 py-1 font-mono text-[12px] text-ink [overflow-wrap:anywhere]">
                {setupCommand}
              </code>
            </p>
          )}
        </div>
      )}

      {loaded && provisioned && (
        <>
          {/* Toolbar: search, kind chips, new-entry */}
          <div className="mb-4 flex flex-wrap items-center gap-2">
            <label className="relative min-w-[12rem] flex-1">
              <MagnifyingGlass
                size={14}
                className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-ink-muted"
              />
              <input
                type="search"
                value={query}
                onChange={e => setQuery(e.target.value)}
                placeholder="Search vault by name, site or #number"
                className="w-full rounded-card border border-line bg-paper py-1.5 pl-8 pr-3 text-[13px] text-ink outline-none placeholder:text-ink-muted focus:border-ink-soft"
              />
            </label>
            {(['all', 'login', 'card', 'note'] as const).map(k => (
              <button
                key={k}
                type="button"
                onClick={() => setKindFilter(k)}
                className={clsx(
                  'rounded-full px-3 py-1 text-[12px] transition-colors',
                  kindFilter === k
                    ? 'bg-ink text-paper'
                    : 'bg-bubble text-ink-soft hover:text-ink',
                )}
              >
                {k === 'all' ? 'All' : KIND_META[k].plural}
              </button>
            ))}
          </div>

          {/* New-entry buttons */}
          {!editor && (
            <div className="mb-4 flex flex-wrap gap-2">
              {(['login', 'card', 'note'] as const).map(k => (
                <button
                  key={k}
                  type="button"
                  onClick={() => startNew(k)}
                  className="inline-flex items-center gap-1.5 rounded-card border border-line bg-paper px-3 py-1.5 text-[13px] text-ink transition-colors hover:bg-bubble"
                >
                  <Plus size={13} weight="bold" />
                  {KIND_META[k].label}
                </button>
              ))}
            </div>
          )}

          {/* Editor (new or edit) */}
          {editor && (
            <VaultEditor
              editor={editor}
              saving={saving}
              onChange={values => setEditor({ ...editor, values })}
              onCancel={() => setEditor(null)}
              onSave={saveEditor}
            />
          )}

          {/* The list */}
          <div className="overflow-hidden rounded-card border border-line bg-paper">
            {visible.length === 0 && (
              <p className="px-4 py-8 text-center text-[13px] text-ink-muted">
                {entries.length === 0
                  ? 'Nothing stored yet — add a login, card or note above.'
                  : 'No entries match.'}
              </p>
            )}
            {visible.map((e, i) => {
              const open = openId === e.id
              const full = revealed[e.id]
              return (
                <div key={e.id} id={`vault-entry-${e.id}`} className={clsx(i > 0 && 'border-t border-line')}>
                  <button
                    type="button"
                    onClick={() => (open ? closeRow(e.id) : openRow(e.id))}
                    className="flex w-full items-center gap-3 px-4 py-3 text-left transition-colors hover:bg-bubble/50"
                  >
                    <span className="text-ink-soft"><KindIcon kind={e.kind} /></span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-[13.5px] font-medium text-ink">
                        {e.label}
                      </span>
                      <span className="block truncate text-[12px] text-ink-muted">
                        <span className="tabular-nums">#{e.id}</span>
                        {subtitleOf(e) && <> · <span>{subtitleOf(e)}</span></>}
                        {e.shared && <> · Shared by {e.shared_by || 'its owner'}</>}
                      </span>
                    </span>
                    {e.updated_at ? (
                      <span className="hidden text-[11px] text-ink-muted sm:block">
                        {relTime(e.updated_at)}
                      </span>
                    ) : null}
                  </button>

                  {open && (
                    <div className="border-t border-line/60 bg-canvas/40 px-4 py-2">
                      {e.kind === 'login' && (
                        // Every field, eye to reveal, pencil to edit in place.
                        // Saves PATCH just that field.
                        <VaultEntryDetail
                          embedded
                          mode="existing"
                          entry={e}
                          loadStored={() => reveal(e.id)}
                          onSaveField={async patch => {
                            await updateVaultEntry(e.id, patch)
                            setRevealed(prev => {
                              const next = { ...prev }
                              delete next[e.id]
                              return next
                            })
                            await load()
                          }}
                          onClose={() => closeRow(e.id)}
                        />
                      )}
                      {e.kind === 'card' && (
                        <>
                          <PlainRow label="Cardholder" value={e.cardholder} />
                          <SecretRow
                            label="Card number"
                            present={!!e.last4}
                            value={full?.card_number ?? null}
                            onNeedReveal={() => reveal(e.id).then(f => f.card_number ?? null)}
                          />
                          <PlainRow
                            label="Expires"
                            value={e.exp_month && e.exp_year ? `${e.exp_month}/${e.exp_year}` : undefined}
                          />
                          <SecretRow
                            label="CVV"
                            present={!!e.has_cvv}
                            value={full?.cvv ?? null}
                            onNeedReveal={() => reveal(e.id).then(f => f.cvv ?? null)}
                          />
                          <PlainRow label="Billing ZIP" value={e.billing_zip} />
                        </>
                      )}
                      {e.kind === 'note' && (
                        <>
                          <PlainRow label="Link" value={e.url} />
                          <SecretRow
                            label="Note"
                            present={!!e.has_value}
                            value={full?.note ?? null}
                            onNeedReveal={() => reveal(e.id).then(f => f.note ?? null)}
                            mono={false}
                          />
                        </>
                      )}

                      {e.shared && e.kind !== 'login' && (
                        <p className="py-1 text-[11px] text-ink-muted">
                          Shared by {e.shared_by || 'its owner'}. You can see and copy it; only they can change it.
                        </p>
                      )}
                      {!e.shared && sharingId === e.id && <VaultShareControl entryId={e.id} />}

                      <div className="flex flex-wrap items-center gap-2 py-2">
                        {!e.shared && (
                        <button
                          type="button"
                          onClick={() => setSharingId(sharingId === e.id ? null : e.id)}
                          aria-expanded={sharingId === e.id}
                          className="inline-flex items-center gap-1.5 rounded-card border border-line bg-paper px-2.5 py-1 text-[12px] text-ink transition-colors hover:bg-bubble"
                        >
                          <UsersThree size={12} /> Share
                        </button>
                        )}
                        {!e.shared && (
                        <button
                          type="button"
                          onClick={() => startEdit(e)}
                          className="inline-flex items-center gap-1.5 rounded-card border border-line bg-paper px-2.5 py-1 text-[12px] text-ink transition-colors hover:bg-bubble"
                        >
                          <PencilSimple size={12} /> Edit
                        </button>
                        )}
                        <button
                          type="button"
                          onClick={() => copyLink(e.id)}
                          title="Copy a link that opens this entry"
                          className="inline-flex items-center gap-1.5 rounded-card border border-line bg-paper px-2.5 py-1 text-[12px] text-ink transition-colors hover:bg-bubble"
                        >
                          <LinkSimple size={12} /> {linkCopied === e.id ? 'Link copied' : 'Copy link'}
                        </button>
                        {pins !== null && (
                          <button
                            type="button"
                            onClick={() => togglePinned(e.id)}
                            title={isPinned(e.id) ? 'Remove from the top of Apps' : 'Pin to the top of your Apps page'}
                            className="inline-flex items-center gap-1.5 rounded-card border border-line bg-paper px-2.5 py-1 text-[12px] text-ink transition-colors hover:bg-bubble"
                          >
                            {isPinned(e.id)
                              ? <><PushPinSlash size={12} /> Unpin from Apps</>
                              : <><PushPin size={12} /> Pin to Apps</>}
                          </button>
                        )}
                        {e.shared ? null : confirmDelete === e.id ? (
                          <>
                            <AccentButton accent="red" size="xs" shape="card" weight="medium" hover="none" className="text-[12px]" onClick={() => doDelete(e.id)}>
                              Delete forever
                            </AccentButton>
                            <button
                              type="button"
                              onClick={() => setConfirmDelete(null)}
                              className="rounded-card px-2 py-1 text-[12px] text-ink-soft hover:text-ink"
                            >
                              Keep it
                            </button>
                          </>
                        ) : (
                          <button
                            type="button"
                            onClick={() => setConfirmDelete(e.id)}
                            className="inline-flex items-center gap-1.5 rounded-card px-2.5 py-1 text-[12px] text-red-deep transition-colors hover:bg-red-soft/40"
                          >
                            <Trash size={12} /> Delete
                          </button>
                        )}
                      </div>
                    </div>
                  )}
                </div>
              )
            })}
          </div>
        </>
      )}
    </div>
  )
}

function VaultEditor({ editor, saving, onChange, onCancel, onSave }: {
  editor: EditorState
  saving: boolean
  onChange: (values: Record<string, string>) => void
  onCancel: () => void
  onSave: () => void
}) {
  const fields = EDITOR_FIELDS[editor.kind]
  const firstRef = useRef<HTMLInputElement | null>(null)
  useEffect(() => { firstRef.current?.focus() }, [])
  const set = (k: string, v: string) => onChange({ ...editor.values, [k]: v })
  // Which secret fields are un-masked right now. A password manager you can't
  // read what you're typing into is the usual way a typo gets saved.
  const [shown, setShown] = useState<Record<string, boolean>>({})
  const toggle = (k: string) => setShown(s => ({ ...s, [k]: !s[k] }))

  return (
    <form
      className="mb-4 rounded-card border border-line bg-paper px-4 py-4"
      onSubmit={e => { e.preventDefault(); onSave() }}
    >
      <p className="mb-3 text-[13px] font-medium text-ink">
        {editor.mode === 'new'
          ? `New ${KIND_META[editor.kind].label.toLowerCase()}`
          : `Edit ${editor.values.label || KIND_META[editor.kind].label.toLowerCase()}`}
      </p>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        {fields.map((f, i) => (
          <label key={f.key} className={clsx('block', f.wide && 'sm:col-span-2')}>
            <span className="mb-1 block text-[12px] text-ink-muted">{f.label}</span>
            <span className="flex items-center gap-1.5">
              {f.textarea ? (
                <textarea
                  value={editor.values[f.key] ?? ''}
                  onChange={e => set(f.key, e.target.value)}
                  rows={4}
                  className="w-full rounded-card border border-line bg-canvas px-2.5 py-1.5 font-mono text-[13px] text-ink outline-none focus:border-ink-soft"
                />
              ) : (
                <input
                  ref={i === 0 ? firstRef : undefined}
                  type={f.secret && !shown[f.key] ? 'password' : 'text'}
                  autoComplete="off"
                  value={editor.values[f.key] ?? ''}
                  onChange={e => set(f.key, e.target.value)}
                  placeholder={f.placeholder}
                  className={clsx(
                    'w-full rounded-card border border-line bg-canvas px-2.5 py-1.5 text-[13px] text-ink outline-none placeholder:text-ink-muted focus:border-ink-soft',
                    f.secret && 'font-mono',
                  )}
                />
              )}
              {f.secret && !f.textarea && (
                <button
                  type="button"
                  title={shown[f.key] ? 'Hide' : 'Show'}
                  onClick={() => toggle(f.key)}
                  className="rounded-card border border-line p-1.5 text-ink-soft transition-colors hover:bg-bubble hover:text-ink"
                >
                  {shown[f.key] ? <EyeSlash size={14} /> : <Eye size={14} />}
                </button>
              )}
              {f.generator && (
                <button
                  type="button"
                  title="Generate a strong password"
                  onClick={() => set(f.key, generatePassword())}
                  className="rounded-card border border-line p-1.5 text-ink-soft transition-colors hover:bg-bubble hover:text-ink"
                >
                  <ArrowsClockwise size={14} />
                </button>
              )}
            </span>
          </label>
        ))}
      </div>
      <div className="mt-4 flex items-center gap-2">
        <button
          type="submit"
          disabled={saving || !(editor.values.label ?? '').trim()}
          className="rounded-card bg-ink px-3.5 py-1.5 text-[13px] font-medium text-paper transition-opacity disabled:opacity-50"
        >
          {saving ? 'Saving…' : editor.mode === 'new' ? 'Add to vault' : 'Save changes'}
        </button>
        <button
          type="button"
          onClick={onCancel}
          className="rounded-card px-3 py-1.5 text-[13px] text-ink-soft transition-colors hover:text-ink"
        >
          Cancel
        </button>
      </div>
    </form>
  )
}
