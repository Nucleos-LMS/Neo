/**
 * Owner-only "Share" panel for one vault entry: share a login
 * with one person or with a whole group.
 *
 * Lists current shares (people + groups) with a remove button each, and adds
 * a person by email or a group from the org's groups. People suggestions come
 * from the org member list when this viewer may read it (admins); everyone
 * else types the email. The server is the gate: guests and emails with no
 * account are refused with a reason, shown inline.
 */
import { useCallback, useEffect, useState } from 'react'
import { UserCircle, UsersThree, X } from '@phosphor-icons/react'
import {
  getOrgMembers,
  getVaultShares,
  listOrgGroups,
  shareVaultEntry,
  unshareVaultEntry,
  type OrgGroup,
  type VaultShares,
  type VaultShareTarget,
} from '../../lib/api'

export function VaultShareControl({ entryId }: { entryId: string }) {
  const [shares, setShares] = useState<VaultShares | null>(null)
  const [groups, setGroups] = useState<OrgGroup[]>([])
  const [people, setPeople] = useState<string[]>([])
  const [email, setEmail] = useState('')
  const [groupId, setGroupId] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      setShares(await getVaultShares(entryId, signal))
    } catch (e) {
      if ((e as { name?: string })?.name !== 'AbortError') {
        setErr(e instanceof Error ? e.message : 'Could not load shares')
      }
    }
  }, [entryId])

  useEffect(() => {
    const ac = new AbortController()
    void load(ac.signal)
    listOrgGroups(ac.signal).then(setGroups).catch(() => setGroups([]))
    // Admin-only on the server; a member just gets no suggestions.
    getOrgMembers(ac.signal)
      .then(r => setPeople(r.members.filter(m => m.role !== 'guest').map(m => m.email)))
      .catch(() => setPeople([]))
    return () => ac.abort()
  }, [load])

  const act = async (fn: () => Promise<VaultShares>) => {
    setBusy(true)
    setErr('')
    try {
      setShares(await fn())
      return true
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Could not update sharing')
      return false
    } finally {
      setBusy(false)
    }
  }
  const add = async (target: VaultShareTarget) => act(() => shareVaultEntry(entryId, target))
  const remove = (target: VaultShareTarget) => act(() => unshareVaultEntry(entryId, target))

  const sharedGroupIds = new Set((shares?.groups ?? []).map(g => g.id))
  const freeGroups = groups.filter(g => !sharedGroupIds.has(g.id))
  const listId = `vault-share-people-${entryId}`
  const empty = shares && shares.people.length === 0 && shares.groups.length === 0

  return (
    <div data-testid="vault-share" className="my-1 rounded-card border border-line bg-paper px-3 py-2 text-[12px] text-ink">
      <p className="mb-1 font-medium">Shared with</p>
      {shares === null && !err && <p className="text-ink-muted">Loading…</p>}
      {empty && <p className="text-ink-muted">Only you. People you share with can see and copy it, but not change it.</p>}
      <ul className="mb-1.5">
        {(shares?.people ?? []).map(p => (
          <li key={`p-${p.email}`} className="flex items-center gap-1.5 py-0.5">
            <UserCircle size={14} className="text-ink-soft" />
            <span className="min-w-0 flex-1 truncate">{p.email}</span>
            <button type="button" aria-label={`Stop sharing with ${p.email}`} disabled={busy}
              onClick={() => void remove({ email: p.email })}
              className="rounded-card p-0.5 text-ink-soft hover:bg-bubble hover:text-ink"><X size={12} /></button>
          </li>
        ))}
        {(shares?.groups ?? []).map(g => (
          <li key={`g-${g.id}`} className="flex items-center gap-1.5 py-0.5">
            <UsersThree size={14} className="text-ink-soft" />
            <span className="min-w-0 flex-1 truncate">
              {g.name}
              {g.member_count != null && <span className="text-ink-muted"> · {g.member_count} {g.member_count === 1 ? 'person' : 'people'}</span>}
            </span>
            <button type="button" aria-label={`Stop sharing with ${g.name}`} disabled={busy}
              onClick={() => void remove({ group_id: g.id })}
              className="rounded-card p-0.5 text-ink-soft hover:bg-bubble hover:text-ink"><X size={12} /></button>
          </li>
        ))}
      </ul>
      <form className="flex flex-wrap items-center gap-1.5"
        onSubmit={e => {
          e.preventDefault()
          const v = email.trim().toLowerCase()
          if (v) void add({ email: v }).then(ok => { if (ok) setEmail('') })
        }}>
        <input aria-label="Share with (email)" type="email" placeholder="name@company.com" list={listId}
          value={email} onChange={e => setEmail(e.target.value)} autoComplete="off"
          className="min-w-0 flex-1 rounded-card border border-line bg-canvas px-2 py-1 text-[12px] text-ink outline-none focus:border-ink-soft" />
        <datalist id={listId}>
          {people.map(p => <option key={p} value={p} />)}
        </datalist>
        <button type="submit" disabled={busy || !email.trim()}
          className="rounded-pill border border-line px-2.5 py-0.5 text-2xs hover:bg-bubble disabled:opacity-50">
          Share
        </button>
      </form>
      {freeGroups.length > 0 && (
        <form className="mt-1.5 flex flex-wrap items-center gap-1.5"
          onSubmit={e => {
            e.preventDefault()
            if (groupId) void add({ group_id: Number(groupId) }).then(ok => { if (ok) setGroupId('') })
          }}>
          <select aria-label="Share with a group" value={groupId} onChange={e => setGroupId(e.target.value)}
            className="min-w-0 flex-1 rounded-card border border-line bg-canvas px-2 py-1 text-[12px] text-ink">
            <option value="">Choose a group…</option>
            {freeGroups.map(g => <option key={g.id} value={String(g.id)}>{g.name}</option>)}
          </select>
          <button type="submit" disabled={busy || !groupId}
            className="rounded-pill border border-line px-2.5 py-0.5 text-2xs hover:bg-bubble disabled:opacity-50">
            Share with group
          </button>
        </form>
      )}
      {err && <p role="alert" className="mt-1 text-[11px] text-red-deep">{err}</p>}
    </div>
  )
}
