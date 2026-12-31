/**
 * Save-to-vault prompts for the streamed browser.
 *
 * Detects a submitted login and offers to save it to the vault.
 * The SERVER detects the submit and holds the plaintext; this
 * component only ever sees {id, action, host, username, label} and answers
 * with save / never / dismiss. An authenticator key found on a setup page is
 * saved automatically (losing it locks the account), so that one shows as
 * "Saved" with an Undo. "Add authenticator" is the manual path: paste the
 * site's setup key (or otpauth:// link) for the page you're on.
 */
import { useEffect, useState } from 'react'
import { Key, ShieldCheck } from '@phosphor-icons/react'

export type CredOffer = {
  id: string
  action: 'save' | 'update' | 'totp' | 'passkey'
  host: string
  username: string
  label: string
  new_password?: boolean
  with_totp?: boolean
  /** The stored entry this capture matches (an id, never a value). */
  entry_id?: string | null
}

export type CredSaved = {
  id?: string
  ok: boolean
  action?: string
  choice?: string
  label?: string
  host?: string
  auto?: boolean
  filled_code?: boolean
  undo?: boolean
  deferred?: boolean
  already?: boolean
  error?: string
  with_totp?: boolean
}

const primaryBtn = 'shrink-0 rounded-pill bg-blue px-2 py-0.5 font-medium text-on-blue hover:opacity-90'
const rowBtn = 'shrink-0 rounded-pill border border-line px-2 py-0.5 hover:bg-bubble'
const box = 'mb-1.5 flex flex-wrap items-center gap-1.5 rounded-card border border-line bg-paper px-2.5 py-1 text-2xs'

export function offerText(o: CredOffer): string {
  const who = o.username ? ` for ${o.username}` : ''
  if (o.action === 'update') return `Update the saved password${who} on ${o.label}?`
  if (o.action === 'totp') return `Save the authenticator key for ${o.label} to the vault?`
  if (o.action === 'passkey') return `Save Neo's new passkey${who} on ${o.host} to the vault?`
  return o.new_password
    ? `Save your new password${who} on ${o.host} to the vault?`
    : `Save this login${who} on ${o.host} to the vault?`
}

export function savedText(r: CredSaved): string {
  if (!r.ok) {
    return r.error === 'vault_not_set_up'
      ? 'The vault is not set up yet, so nothing was saved.'
      : r.error === 'bad_key'
        ? "That isn't an authenticator setup key. Copy the key the site shows under \"can't scan\"."
        : r.error === 'no_site'
          ? 'Open the site first, then add its authenticator.'
          : 'That prompt expired. Submit the form again to get a new one.'
  }
  if (r.choice === 'never') return `Won't ask again for ${r.host || 'this site'} in this browser.`
  if (r.choice === 'dismiss') return ''
  if (r.already && r.action === 'saved') return `Already saved in your vault${r.label ? ` as ${r.label}` : ''}.`
  if (r.already) return 'That authenticator is already in the vault.'
  if (r.action === 'passkey') {
    return `Saved Neo's passkey${r.label ? ` as ${r.label}` : ''}. Neo can sign in with it on ${r.host || 'this site'}.`
  }
  if (r.action === 'totp') {
    if (r.deferred) return 'The key will be saved with the login.'
    const head = `${r.auto ? 'Authenticator detected. ' : ''}Saved the key to ${r.label || 'the vault'}`
    return r.filled_code ? `${head} and typed the first code. Tap Verify on the page.` : `${head}. Neo can make its codes now.`
  }
  return `Saved to the vault${r.label ? ` as ${r.label}` : ''}${r.with_totp ? ' with its authenticator' : ''}.`
}

export function PaneSavePrompt({
  offer,
  saved,
  onReply,
  onUndo,
  onDone,
  onDetails,
  detailsOpen = false,
}: {
  offer: CredOffer | null
  saved: CredSaved | null
  onReply: (id: string, choice: 'save' | 'never' | 'dismiss') => void
  onUndo: (id: string) => void
  onDone: () => void
  /** Open the entry: the matched one (update) or a new one prefilled. */
  onDetails?: (offer: CredOffer) => void
  detailsOpen?: boolean
}) {
  // One tap per offer: the first Save/Never locks the bar until
  // the server answers, so a second tap can't send a duplicate reply. If no
  // answer comes (a socket that never reopens) the bar unlocks again.
  const [pendingId, setPendingId] = useState<string | null>(null)
  const pending = !!offer && pendingId === offer.id
  useEffect(() => {
    if (!pending) return
    const t = window.setTimeout(() => setPendingId(null), 15_000)
    return () => window.clearTimeout(t)
  }, [pending])
  const answer = (id: string, choice: 'save' | 'never' | 'dismiss') => {
    if (pending) return
    if (choice !== 'dismiss') setPendingId(id)
    onReply(id, choice)
  }
  if (offer) {
    return (
      <div role="group" aria-label="Save to vault" data-testid="cred-offer" aria-busy={pending} className={box}>
        <Key size={12} className="shrink-0 text-ink-soft" />
        <span className="min-w-0 flex-1 text-ink">{offerText(offer)}</span>
        <button
          type="button"
          className={`${primaryBtn} disabled:opacity-60`}
          disabled={pending}
          onClick={() => answer(offer.id, 'save')}
        >
          {pending ? 'Saving…' : offer.action === 'update' ? 'Update' : 'Save'}
        </button>
        {onDetails && offer.action !== 'totp' && offer.action !== 'passkey' && (
          <button
            type="button"
            data-testid="cred-details"
            aria-expanded={detailsOpen}
            className={rowBtn}
            onClick={() => onDetails(offer)}
          >
            {detailsOpen ? 'Hide details' : 'Details'}
          </button>
        )}
        <button type="button" className={rowBtn} disabled={pending} onClick={() => answer(offer.id, 'never')}>
          Never for this site
        </button>
        <button type="button" className={rowBtn} disabled={pending} onClick={() => answer(offer.id, 'dismiss')}>
          Not now
        </button>
      </div>
    )
  }
  const text = saved ? savedText(saved) : ''
  if (!saved || !text) return null
  return (
    <div role="status" data-testid="cred-saved" className={box}>
      <ShieldCheck size={12} className="shrink-0 text-ink-soft" />
      <span className="min-w-0 flex-1 text-ink">{text}</span>
      {saved.undo && saved.id && (
        <button type="button" className={rowBtn} onClick={() => onUndo(saved.id as string)}>
          Undo
        </button>
      )}
      <button type="button" className={rowBtn} aria-label="Dismiss" onClick={onDone}>
        OK
      </button>
    </div>
  )
}

/** "Add authenticator": paste the setup key for the page you're on. */
export function AddAuthenticator({ host, onAdd }: { host: string; onAdd: (value: string) => void }) {
  const [open, setOpen] = useState(false)
  const [v, setV] = useState('')
  if (!open) {
    return (
      <button type="button" data-testid="add-totp" className={`${rowBtn} mb-1.5 self-start text-2xs`} onClick={() => setOpen(true)}>
        Add authenticator for {host || 'this site'}
      </button>
    )
  }
  return (
    <form
      data-testid="add-totp-form"
      className={box}
      onSubmit={e => {
        e.preventDefault()
        if (!v.trim()) return
        onAdd(v.trim())
        setV('')
        setOpen(false)
      }}
    >
      <input
        aria-label="Authenticator setup key"
        placeholder="Setup key or otpauth:// link from the site"
        value={v}
        onChange={e => setV(e.target.value)}
        autoCapitalize="off"
        autoCorrect="off"
        autoComplete="off"
        spellCheck={false}
        className="min-w-0 flex-1 rounded-pill border border-line bg-paper px-2 py-0.5 text-2xs"
      />
      <button type="submit" className={primaryBtn}>
        Save key
      </button>
      <button type="button" className={rowBtn} onClick={() => setOpen(false)}>
        Cancel
      </button>
    </form>
  )
}
