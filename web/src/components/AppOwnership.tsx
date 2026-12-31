import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import clsx from 'clsx'
import { AccentButton, GhostButton } from './ui'
import {
  PencilSimple, Copy, ChatText, Check, X, Archive, Trash, UsersThree,
} from '@phosphor-icons/react'
import {
  setAppVisibility, updateOrgApp, copyOrgApp, suggestOrgAppChange,
  shareOrgApp, unshareOrgApp, shareOrgAppGroup, unshareOrgAppGroup,
  addOrgAppOwner, removeOrgAppOwner, setOrgAppArchived, deleteOrgApp,
  chatAboutOrgApp,
  listOrgGroups, type OrgApp, type OrgGroup,
} from '../lib/api'
import { ContactPillInput } from './ContactPillInput'

/**
 * Ownership + app-sharing controls for a RUNTIME app record.
 *
 * Renders nothing for a built-in integration, deliberately: built-ins belong
 * to the deployment, not to a person, so "owned by" and "shared with" are
 * meaningless for them and inventing an owner would be a lie.
 *
 * TWO SHARING AXES, kept visually separate because conflating them is how an
 * account gets leaked:
 *   - THIS control — who can SEE the app (and connect their own login to it)
 *   - the "Sharing" pills above — whose CREDENTIAL a request may use
 * Sharing the app lets a teammate use the tool as themselves. Sharing the
 * credential lets them act as you.
 *
 * WHO MANAGES: the owner, a co-owner the owner appointed,
 * or an org super admin. Managing covers rename/share/archive/delete.
 * Appointing co-owners stays with the owner (and super admins) — management
 * is delegable, the power to delegate is not.
 *
 * People are picked with the SAME typeahead the thread share uses
 * (ContactPillInput) — one UX for "add a person" everywhere. Groups come from
 * Settings → Groups and resolve membership live.
 *
 * "Public" is shown DISABLED with its reason rather than omitted, so the
 * ceiling is legible instead of looking like an oversight (
 * public waits on security safeguards).
 *
 * A non-manager gets two real options instead of a dead end — copy, or
 * suggest a change — because "you can't edit this" with no alternative pushes
 * people into divergent copies of shared config.
 */

const VISIBILITIES = [
  { id: 'private', label: 'Just me' },
  { id: 'org', label: 'My org' },
  { id: 'org_guests', label: 'Org + guests' },
] as const

type Props = {
  app: OrgApp
  /** the signed-in person's canonical email */
  me: string | null
  /** their org role when the caller knows it — lets a super admin manage */
  role?: string | null
  onChanged: () => void
}

export function AppOwnership({ app, me, role, onChanged }: Props) {
  const navigate = useNavigate()
  const owner = (app._owner ?? '').toLowerCase()
  const meLower = (me ?? '').toLowerCase()
  const mine = !!me && owner === meLower
  const coOwner = !!me && (app._owners ?? []).includes(meLower)
  const superAdmin = role === 'super_admin' || role === 'owner'
  const manages = mine || coOwner || superAdmin
  // Only the owner (or a super admin) hands out owner powers.
  const mayDelegate = mine || superAdmin
  const visibility = app._visibility ?? 'private'

  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState<{ level: 'ok' | 'err'; text: string } | null>(null)
  const [renaming, setRenaming] = useState(false)
  const [draftName, setDraftName] = useState(app.display_name)
  const [suggesting, setSuggesting] = useState(false)
  const [suggestion, setSuggestion] = useState('')
  const [confirmingDelete, setConfirmingDelete] = useState(false)
  // Named shares / co-owners / group shares, kept locally so a change shows
  // instantly. The server returns the authoritative list on every write, so
  // none of these can drift.
  const [people, setPeople] = useState<string[]>(app._shared_with ?? [])
  const [owners, setOwners] = useState<string[]>(app._owners ?? [])
  const [groupIds, setGroupIds] = useState<number[]>(app._group_shares ?? [])
  const [allGroups, setAllGroups] = useState<OrgGroup[] | null>(null)

  useEffect(() => {
    if (!manages || allGroups !== null) return
    let on = true
    listOrgGroups().then(gs => { if (on) setAllGroups(gs) })
    return () => { on = false }
  }, [manages, allGroups])

  // "Done" fades by itself. A refusal stays until the next action: it can name
  // a command the person has to copy (deleting an app whose service would not
  // stop), and six seconds is not enough for that.
  const noteTimer = useRef<number | undefined>(undefined)
  useEffect(() => () => window.clearTimeout(noteTimer.current), [])
  const say = (level: 'ok' | 'err', text: string) => {
    window.clearTimeout(noteTimer.current)
    setNote({ level, text })
    if (level === 'ok') {
      noteTimer.current = window.setTimeout(() => setNote(null), 6000)
    }
  }

  const run = async (fn: () => Promise<{ ok?: boolean; error?: string }>,
                     okText: string) => {
    if (busy) return
    setBusy(true)
    setNote(null)
    try {
      const r = await fn()
      if (r.ok) {
        say('ok', okText)
        onChanged()
      } else {
        say('err', r.error || 'That didn’t work.')
      }
    } catch {
      say('err', 'That didn’t work.')
    } finally {
      setBusy(false)
    }
  }

  /**
   * Open a thread about this app and GO THERE.
   *
   * Not `run()`: that reports "done" in place and calls onChanged, which is
   * right for a rename but wrong here — the whole value is landing in the
   * thread. A success that leaves you on the settings page is the same dead
   * end the button exists to remove.
   */
  const openChat = async () => {
    if (busy) return
    setBusy(true)
    try {
      const r = await chatAboutOrgApp(app.slug)
      if (r.ok && r.task_number) {
        // navigate(), not window.location: this is the SPA's own route
        // (`/tasks/:taskNumber` under basename `/app`), so a router push keeps
        // the session, the tab strip and the socket. A full page load would
        // also have to spell the basename itself, which is how the first cut
        // of this ended up pointing at a path that does not exist.
        navigate(`/tasks/${r.task_number}`)
        return
      }
      say('err', r.detail || r.error || 'Couldn’t open a thread.')
    } catch {
      say('err', 'Couldn’t open a thread.')
    } finally {
      setBusy(false)
    }
  }

  const groupName = (id: number) =>
    allGroups?.find(g => g.id === id)?.name ?? `group ${id}`
  const shareableGroups = (allGroups ?? []).filter(g => !groupIds.includes(g.id))

  return (
    <div className="flex flex-col gap-2 rounded-card border border-line bg-canvas px-3 py-2.5">
      {/* who owns it */}
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-2xs font-medium uppercase tracking-wide text-ink-muted">
          App
        </span>
        <span className="text-2xs text-ink-soft">
          {mine ? 'Owned by you'
            : coOwner ? `Co-owned by you · ${owner.split('@')[0]}’s app`
            : owner ? `Shared by ${owner.split('@')[0]}` : 'Runtime app'}
        </span>
        {app._archived && (
          <span className="rounded-pill border border-line px-1.5 py-0.5 text-[9px] text-ink-muted">
            archived
          </span>
        )}
        {!manages && (
          <span className="rounded-pill border border-line px-1.5 py-0.5 text-[9px] text-ink-muted">
            view only
          </span>
        )}
      </div>

      {/* who can SEE it */}
      {manages && (
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-2xs text-ink-muted">Visible to</span>
          <span className="inline-flex overflow-hidden rounded-pill border border-line">
            {VISIBILITIES.map(v => (
              <button
                key={v.id}
                type="button"
                disabled={busy}
                onClick={() => run(
                  () => setAppVisibility(app.slug, v.id),
                  v.id === 'private' ? 'Only you can see it now.'
                    : `Visible to ${v.label.toLowerCase()}.`,
                )}
                className={clsx(
                  'border-l border-line px-2.5 py-1 text-2xs font-medium transition-colors first:border-l-0 disabled:opacity-50',
                  visibility === v.id
                    ? 'bg-bubble text-ink'
                    : 'text-ink-muted hover:text-ink',
                )}
              >
                {v.label}
              </button>
            ))}
            <span
              title="Public sharing opens an app beyond your org. It stays off until the safeguards for that are in place."
              className="cursor-not-allowed border-l border-line px-2.5 py-1 text-2xs font-medium text-ink-muted/50"
            >
              Public
            </span>
          </span>
        </div>
      )}

      {/* named people — the second sharing axis. Independent of visibility: an
          app can stay "Just me" and still be shared with three named people.
          Removing someone takes effect on their next request. The picker is
          the SAME typeahead threads use — one add-a-person UX everywhere. */}
      {manages && (
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-2xs text-ink-muted">Shared with</span>
          {people.length === 0 && groupIds.length === 0 && (
            <span className="text-2xs text-ink-muted/70">
              {visibility === 'private' ? 'nobody yet' : 'nobody by name'}
            </span>
          )}
          {people.map(email => (
            <span
              key={email}
              className="inline-flex items-center gap-1 rounded-pill border border-line bg-paper px-2 py-0.5 text-2xs text-ink-soft"
            >
              {email}
              <button
                type="button"
                disabled={busy}
                aria-label={`Stop sharing with ${email}`}
                onClick={() => run(async () => {
                  const r = await unshareOrgApp(app.slug, email)
                  if (r.ok) setPeople(r.shared_with ?? [])
                  return r
                }, `${email.split('@')[0]} can’t see it anymore.`)}
                className="text-ink-muted hover:text-red disabled:opacity-50"
              >
                <X size={9} weight="bold" />
              </button>
            </span>
          ))}
          {groupIds.map(gid => (
            <span
              key={`g${gid}`}
              className="inline-flex items-center gap-1 rounded-pill border border-line bg-paper px-2 py-0.5 text-2xs text-ink-soft"
            >
              <UsersThree size={10} weight="bold" className="text-ink-muted" />
              {groupName(gid)}
              <button
                type="button"
                disabled={busy}
                aria-label={`Stop sharing with the ${groupName(gid)} group`}
                onClick={() => run(async () => {
                  const r = await unshareOrgAppGroup(app.slug, gid)
                  if (r.ok) setGroupIds(r.group_shares ?? [])
                  return r
                }, `The ${groupName(gid)} group can’t see it anymore.`)}
                className="text-ink-muted hover:text-red disabled:opacity-50"
              >
                <X size={9} weight="bold" />
              </button>
            </span>
          ))}
          <span className="w-48">
            <ContactPillInput
              value={[]}
              onChange={next => {
                const email = (next[next.length - 1] ?? '').trim().toLowerCase()
                if (!email.includes('@')) return
                run(async () => {
                  const r = await shareOrgApp(app.slug, email)
                  if (r.ok) setPeople(r.shared_with ?? [])
                  return r
                }, `${email.split('@')[0]} can see it now.`)
              }}
              placeholder="Add a person…"
              ariaLabel="Share with a person"
            />
          </span>
          {shareableGroups.length > 0 && (
            <select
              value=""
              disabled={busy}
              aria-label="Share with a group"
              onChange={e => {
                const gid = Number(e.target.value)
                if (!gid) return
                run(async () => {
                  const r = await shareOrgAppGroup(app.slug, gid)
                  if (r.ok) setGroupIds(r.group_shares ?? [])
                  return r
                }, `The ${groupName(gid)} group can see it now.`)
              }}
              className="rounded-pill border border-dashed border-line bg-paper px-2 py-0.5 text-2xs text-ink-muted focus:outline-none focus:ring-1 focus:ring-echo/40"
            >
              <option value="">+ group…</option>
              {shareableGroups.map(g => (
                <option key={g.id} value={g.id}>
                  {g.name}{g.member_count != null ? ` (${g.member_count})` : ''}
                </option>
              ))}
            </select>
          )}
        </div>
      )}

      {/* co-owners — people who MANAGE the app like the owner. Only the owner
          (or a super admin) appoints; a co-owner cannot mint more co-owners. */}
      {manages && (owners.length > 0 || mayDelegate) && (
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-2xs text-ink-muted">Owners</span>
          <span className="rounded-pill border border-line bg-paper px-2 py-0.5 text-2xs text-ink-soft">
            {owner || '—'}
          </span>
          {owners.map(email => (
            <span
              key={email}
              className="inline-flex items-center gap-1 rounded-pill border border-line bg-paper px-2 py-0.5 text-2xs text-ink-soft"
            >
              {email}
              {mayDelegate && (
                <button
                  type="button"
                  disabled={busy}
                  aria-label={`Remove ${email} as a co-owner`}
                  onClick={() => run(async () => {
                    const r = await removeOrgAppOwner(app.slug, email)
                    if (r.ok) setOwners(r.owners ?? [])
                    return r
                  }, `${email.split('@')[0]} no longer manages it.`)}
                  className="text-ink-muted hover:text-red disabled:opacity-50"
                >
                  <X size={9} weight="bold" />
                </button>
              )}
            </span>
          ))}
          {mayDelegate && (
            <span className="w-48">
              <ContactPillInput
                value={[]}
                onChange={next => {
                  const email = (next[next.length - 1] ?? '').trim().toLowerCase()
                  if (!email.includes('@')) return
                  run(async () => {
                    const r = await addOrgAppOwner(app.slug, email)
                    if (r.ok) setOwners(r.owners ?? [])
                    return r
                  }, `${email.split('@')[0]} can manage it now.`)
                }}
                placeholder="Add a co-owner…"
                ariaLabel="Appoint a co-owner"
              />
            </span>
          )}
        </div>
      )}

      {/* what you can do about it */}
      <div className="flex flex-wrap items-center gap-1.5">
        {manages ? (
          renaming ? (
            <span className="flex items-center gap-1.5">
              <input
                value={draftName}
                autoFocus
                onChange={e => setDraftName(e.target.value)}
                className="w-44 rounded-card border border-line bg-paper px-2 py-1 text-2xs text-ink focus:outline-none focus:ring-1 focus:ring-echo/40"
              />
              <AccentButton accent="echo-deep" size="xs" className="gap-1" disabled={busy || !draftName.trim()}
                onClick={async () => {
                  await run(
                    () => updateOrgApp(app.slug, { display_name: draftName.trim() }),
                    'Renamed.',
                  )
                  setRenaming(false)
                }}>
                <Check size={11} weight="bold" /> Save
              </AccentButton>
              <GhostButton tone="muted" size="xs" className="px-2 py-1 font-normal" onClick={() => { setRenaming(false); setDraftName(app.display_name) }}>
                <X size={11} weight="bold" />
              </GhostButton>
            </span>
          ) : (
            <>
              <GhostButton size="xs" className="gap-1" disabled={busy} onClick={openChat}
                title="Open a thread already pointed at this app">
                <ChatText size={11} weight="bold" /> Chat about this app
              </GhostButton>
              <GhostButton size="xs" className="gap-1" onClick={() => setRenaming(true)}>
                <PencilSimple size={11} weight="bold" /> Rename
              </GhostButton>
              <GhostButton size="xs" className="gap-1" disabled={busy}
                onClick={() => run(
                  () => setOrgAppArchived(app.slug, !app._archived),
                  app._archived
                    ? 'Restored — it’s back in the gallery.'
                    : 'Archived — hidden from the gallery, nothing deleted.',
                )}>
                <Archive size={11} weight="bold" />
                {app._archived ? 'Restore' : 'Archive'}
              </GhostButton>
              {confirmingDelete ? (
                <span className="inline-flex flex-wrap items-center gap-1.5">
                  <span className="text-2xs text-red">
                    {app._remove_note
                      ? `Remove ${app.display_name} from Neo? ${app._remove_note}`
                      : 'Delete for good? Its pages, data and shares go with it.'}
                  </span>
                  <AccentButton accent="red" size="xs" disabled={busy}
                    onClick={() => run(
                      () => deleteOrgApp(app.slug),
                      app._remove_note ? 'Removed from Neo.' : 'Deleted.',
                    )}>
                    {app._remove_note ? 'Remove for everyone' : 'Delete'}
                  </AccentButton>
                  <GhostButton tone="muted" size="xs" className="px-2 py-1 font-normal" onClick={() => setConfirmingDelete(false)}>
                    Keep it
                  </GhostButton>
                </span>
              ) : (
                <GhostButton tone="danger" size="xs" className="gap-1" disabled={busy}
                  onClick={() => setConfirmingDelete(true)}>
                  <Trash size={11} weight="bold" /> {app._remove_note ? 'Remove from Neo' : 'Delete'}
                </GhostButton>
              )}
            </>
          )
        ) : (
          <>
            <GhostButton size="xs" className="gap-1" disabled={busy}
              onClick={() => run(() => copyOrgApp(app.slug),
                                 'Copied — it’s yours and private. Connect it to start.')}>
              <Copy size={11} weight="bold" /> Make my own copy
            </GhostButton>
            <GhostButton size="xs" className="gap-1" onClick={() => setSuggesting(s => !s)}>
              <ChatText size={11} weight="bold" /> Suggest a change
            </GhostButton>
          </>
        )}
      </div>

      {suggesting && !manages && (
        <div className="flex flex-col gap-1.5">
          <textarea
            value={suggestion}
            onChange={e => setSuggestion(e.target.value)}
            rows={2}
            placeholder={`What should ${owner.split('@')[0] || 'the owner'} change?`}
            className="w-full rounded-card border border-line bg-paper px-2 py-1.5 text-2xs text-ink focus:outline-none focus:ring-1 focus:ring-echo/40"
          />
          <span className="flex items-center gap-2">
            <AccentButton accent="echo-deep" size="xs" uppercase className="px-3" disabled={busy || !suggestion.trim()}
              onClick={async () => {
                await run(
                  () => suggestOrgAppChange(app.slug, suggestion.trim()),
                  `Sent to ${owner.split('@')[0] || 'the owner'}.`,
                )
                setSuggestion('')
                setSuggesting(false)
              }}>
              Send
            </AccentButton>
            <span className="text-[10px] text-ink-muted">
              Goes to them wherever they get notifications.
            </span>
          </span>
        </div>
      )}

      {note && (
        <span className={clsx('text-2xs', note.level === 'ok' ? 'text-green' : 'text-red')}>
          {note.text}
        </span>
      )}
    </div>
  )
}
