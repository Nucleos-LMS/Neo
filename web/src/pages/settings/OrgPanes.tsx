import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { OrgAiKeySection } from './OrgAiKeySection'
import { SafeDefaultsSection } from './SafeDefaultsSection'
import clsx from 'clsx'
import { AccentButton } from '../../components/ui'
import { PaperPlaneTilt, Trash, Globe, Plus, ShieldCheck, MicrosoftTeamsLogo, Check } from '@phosphor-icons/react'
import { useRefreshHandler } from '../../lib/refresh'
import { fmtUSD } from '../../lib/money'
import {
  getGuestLinksEnabled, setGuestLinksEnabled,
  getMe,
  isAdminRole,
  getOrgMembers,
  inviteMember,
  setMemberRole,
  removeMember,
  restoreStrayMember,
  getOrgDomains,
  addOrgDomain,
  removeOrgDomain,
  getOrgSettings,
  setOrgAllowAll,
  setOrgAppScratchMaxMb,
  setOrgModels,
  getModels,
  type ModelOption,
  getModelRoutes,
  setModelRoute,
  getModelSpend,
  type ModelRouteRow,
  type ModelSpend,
  getTeamsChannels,
  setTeamsChannel,
  type OrgMember,
  type OrgDomain,
  type TeamsChannel,
  listOrgGroups,
  getOrgGroup,
  createOrgGroup,
  renameOrgGroup,
  deleteOrgGroup,
  addOrgGroupMember,
  removeOrgGroupMember,
  type OrgGroup,
} from '../../lib/api'
import { ContactPillInput } from '../../components/ContactPillInput'
import { ModelSelect } from '../../components/ModelMenu'

/**
 * Organization panes — the old standalone /organization page, split into
 * Settings subpages ("it was supposed to get subpages ...
 * the GitHub responsive org settings"). Members (people + invites), Access
 * (who can sign in), Approvals (Teams holds). Each pane loads only its own
 * data; all of them are admin-gated (the API 403s non-admins regardless).
 */

function relTime(epoch: number | null): string {
  if (!epoch) return 'never'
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

const ROLE_STYLE: Record<string, string> = {
  super_admin: 'bg-purple-soft text-purple-deep',
  owner: 'bg-purple-soft text-purple-deep', // legacy spelling of super_admin
  admin: 'bg-blue-soft text-blue-deep',
  member: 'bg-bubble text-ink-soft',
  guest: 'bg-sand-soft text-ink-soft',
}

function initialsOf(label: string): string {
  const parts = label.replace(/@.*/, '').split(/[.\s_-]+/).filter(Boolean)
  const chars = (parts[0]?.[0] ?? '') + (parts[1]?.[0] ?? '')
  return (chars || label[0] || '?').toUpperCase()
}

/** Per-pane role fetch + loader: runs `fetchData` only once the user is known
 *  to be an admin, and re-runs it on the app-wide refresh gesture. */
export function useAdminPane(fetchData: (signal?: AbortSignal) => Promise<void>) {
  const [role, setRole] = useState<string | null>(null)
  const [email, setEmail] = useState('')
  const [error, setError] = useState<string | null>(null)

  const load = useCallback((signal?: AbortSignal) => {
    return getMe(signal)
      .then(me => {
        setRole(me.role ?? 'member')
        setEmail((me.email ?? '').trim().toLowerCase())
        if (!isAdminRole(me.role)) return
        return fetchData(signal).then(() => setError(null))
      })
      .catch(e => {
        if (signal?.aborted) return
        setError(e instanceof Error ? e.message : 'Failed to load organization')
      })
  }, [fetchData])

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal)
    return () => ctrl.abort()
  }, [load])
  useRefreshHandler(() => load())

  return { role, email, error, setError, load }
}

/** Shared pane chrome: title, blurb, and the non-admin wall. */
export function PaneShell({ title, blurb, role, error, children }: {
  title: string
  blurb: ReactNode
  role: string | null
  error: string | null
  children: ReactNode
}) {
  return (
    <div className="max-w-[46rem]">
      <header className="mb-5">
        <h2 className="text-[17px] font-medium text-ink">{title}</h2>
        <p className="mt-1 text-[13px] text-ink-muted">{blurb}</p>
      </header>
      {role && !isAdminRole(role) ? (
        <div className="py-14 text-center">
          <ShieldCheck size={30} weight="duotone" className="mx-auto text-ink-muted" />
          <p className="mt-3 text-[15px] font-medium text-ink">Admins only</p>
          <p className="mt-1 text-[13px] text-ink-muted">
            Organization settings are available to owners and admins.
          </p>
        </div>
      ) : (
        <div className="flex flex-col gap-4">
          {error && (
            <p className="rounded-card border border-red/30 bg-red-soft/40 px-4 py-2 text-[13px] text-red-deep">
              {error}
            </p>
          )}
          {children}
        </div>
      )}
    </div>
  )
}


// ---------------------------------------------------------------------------
// Models — which models this org permits, and what a new thread is born on.
// ---------------------------------------------------------------------------
//
// "A new area models in org settings where different models
// are allowed". Model choice is a spend decision as much as a capability one
// (Fable 5.2 is $8/$40 per MTok against Opus 5.5's $4/$20 for the same context),
// so it belongs to the org, not to whoever happens to open a thread picker.
//
// The allowlist binds every surface that can choose a model — the thread
// picker, the personal new-thread default and the org default — because an
// allowlist only some surfaces honour is a suggestion, not a policy.

export function OrgModelsPane() {
  // The FULL server list, not /models: that endpoint is already filtered by
  // the very allowlist this pane edits, so reading it here would make
  // un-ticking a model hide the tickbox that un-ticks it.
  const ALL: ModelOption[] = [
    { id: '', label: 'Default (Opus)', sub: 'Server default — deep reasoning' },
    { id: 'claude-opus-5-6', label: 'Opus 5.6', sub: 'Deep reasoning' },
    { id: 'claude-sonnet-5-6', label: 'Sonnet 5.6', sub: 'Fast, capable' },
    { id: 'claude-haiku-5-5', label: 'Haiku 5.5', sub: 'Fastest, cheapest' },
    { id: 'claude-fable-5-2', label: 'Fable 5.2', sub: 'Most capable, pricier' },
  ]
  const [allowed, setAllowed] = useState<string[]>([])
  const [defaultModel, setDefaultModel] = useState('')
  // Older models, only for the default's "More models" section.
  const [legacy, setLegacy] = useState<ModelOption[]>([])
  const [saving, setSaving] = useState(false)

  const fetchData = useCallback((signal?: AbortSignal) =>
    Promise.all([getOrgSettings(signal), getModels().catch(() => null)])
      .then(([s, m]) => {
        setLegacy((m?.models ?? []).filter(o => o.legacy))
        setAllowed(s.allowed_models ?? [])
        setDefaultModel(s.default_model ?? '')
      }), [])
  const { role, error, setError } = useAdminPane(fetchData)

  const restricted = allowed.length > 0
  const isOn = (id: string) => !restricted || allowed.includes(id)

  const save = async (patch: { allowed_models?: string[]; default_model?: string }) => {
    setSaving(true)
    try {
      const s = await setOrgModels(patch)
      setAllowed(s.allowed_models ?? [])
      setDefaultModel(s.default_model ?? '')
      setError(null)
    } catch (e) {
      // Re-read rather than guess: the server refuses an allowlist that
      // excludes the org default, and the stored value is the truth.
      await fetchData()
      setError(e instanceof Error ? e.message : 'Could not update models')
    } finally {
      setSaving(false)
    }
  }

  const toggle = async (id: string) => {
    // First tick turns an unrestricted org into a restricted one, so it has
    // to start from "everything", not from an empty list.
    const base = restricted ? allowed : ALL.map(m => m.id)
    const next = base.includes(id) ? base.filter(x => x !== id) : [...base, id]
    if (next.length === 0) {
      setError('Allow at least one model.')
      return
    }
    // Ticking every model back on is the same thing as no restriction.
    await save({ allowed_models: next.length === ALL.length ? [] : next })
  }

  return (
    <PaneShell
      title="Models"
      blurb="Which Claude models anyone here can run, and what a new thread starts on."
      role={role} error={error}
    >
      <section className="rounded-card border border-line bg-paper p-5">
        <h3 className="text-[15px] font-medium text-ink">Allowed models</h3>
        <p className="mt-1 text-[13px] text-ink-muted">
          Un-tick a model to take it off every picker in the org. Models differ
          several-fold in price for the same work, so this is a spend control
          as much as a capability one.
        </p>
        <div className="mt-3 flex flex-col gap-2">
          {ALL.map(m => (
            <button
              key={m.id || 'default'}
              type="button"
              role="switch"
              aria-checked={isOn(m.id)}
              disabled={saving}
              onClick={() => toggle(m.id)}
              className={clsx(
                'flex items-center justify-between gap-3 rounded-lg border px-3 py-2.5 text-left transition-colors',
                isOn(m.id) ? 'border-echo/40 bg-echo-soft/30' : 'border-line bg-bubble/40',
                saving && 'opacity-60',
              )}
            >
              <span className="min-w-0">
                <span className="block text-[14px] font-medium text-ink">{m.label}</span>
                {m.sub && <span className="block text-2xs text-ink-muted">{m.sub}</span>}
              </span>
              <span
                className={clsx(
                  'flex h-5 w-5 shrink-0 items-center justify-center rounded-md border',
                  isOn(m.id) ? 'border-echo bg-echo text-on-echo' : 'border-line2',
                )}
              >
                {isOn(m.id) && <Check size={13} weight="bold" />}
              </span>
            </button>
          ))}
        </div>
        <p className="mt-3 text-2xs text-ink-muted">
          {restricted
            ? 'Restricted — only the ticked models can be chosen.'
            : 'No restriction — every model above is available.'}
        </p>
      </section>

      <section className="rounded-card border border-line bg-paper p-5">
        <h3 className="text-[15px] font-medium text-ink">Default for new threads</h3>
        <p className="mt-1 text-[13px] text-ink-muted">
          What a thread starts on when the person has no preference of their
          own. It has to be one of the allowed models above.
        </p>
        <ModelSelect
          ariaLabel="Default model for new threads"
          className="mt-3 w-full"
          value={defaultModel}
          disabled={saving}
          onChange={id => save({ default_model: id })}
          options={[...ALL.filter(m => isOn(m.id)), ...legacy.filter(m => isOn(m.id))]}
        />
      </section>

      <OrgAiKeySection superAdmin={role === 'super_admin' || role === 'owner'} />
      <ModelRoutingSection superAdmin={role === 'super_admin' || role === 'owner'} />
      <ModelSpendSection />
    </PaneShell>
  )
}

// ---------------------------------------------------------------------------
// Routing (E4.1) — which model each of Neo's PURPOSES runs on. These are the
// one-shot calls Neo makes on its own behalf (the topic router, task search,
// the brief…), not the agent a thread runs on; that is the picker above.
// ---------------------------------------------------------------------------

const SOURCE_LABEL: Record<ModelRouteRow['source'], string> = {
  route: 'set here',
  env: 'pinned on the box',
  default: 'tier default',
}

function ModelRoutingSection({ superAdmin }: { superAdmin: boolean }) {
  const [rows, setRows] = useState<ModelRouteRow[]>([])
  const [options, setOptions] = useState<ModelOption[]>([])
  const [enabled, setEnabled] = useState(true)
  const [busy, setBusy] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const load = useCallback((signal?: AbortSignal) =>
    getModelRoutes(signal).then(r => {
      setRows(r.purposes)
      setOptions(r.options)
      setEnabled(r.enabled)
    }).catch(e => { if (!signal?.aborted) setErr(e instanceof Error ? e.message : 'Could not load routes') }),
  [])
  useEffect(() => {
    const ac = new AbortController()
    void load(ac.signal)
    return () => ac.abort()
  }, [load])
  useRefreshHandler(() => load())

  const labelOf = (id: string) => options.find(o => o.id === id)?.label ?? id

  const change = async (slug: string, model: string) => {
    setBusy(slug)
    try {
      const r = await setModelRoute(slug, model)
      setRows(prev => prev.map(x => (x.slug === slug ? { ...x, upgraded_from: undefined, ...r.purpose } : x)))
      setErr(null)
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Could not change the route')
      await load()
    } finally {
      setBusy(null)
    }
  }

  return (
    <section className="rounded-card border border-line bg-paper p-5">
      <h3 className="text-[15px] font-medium text-ink">Routing</h3>
      <p className="mt-1 text-[13px] text-ink-muted">
        The model behind each of Neo's own calls — routing, search, summaries,
        the brief. A row set here beats a pin on the server and takes effect
        within thirty seconds, no restart. External models appear once their
        provider is connected.
      </p>
      {!enabled && (
        <p className="mt-2 text-2xs text-amber">Routing is switched off on the server (ECHO_MODEL_ROUTES=0); these rows are ignored.</p>
      )}
      {err && <p className="mt-2 text-2xs text-danger">{err}</p>}
      <div className="mt-3 divide-y divide-line">
        {rows.map(r => (
          <div key={r.slug} className="flex items-center gap-3 py-2">
            <div className="min-w-0 flex-1">
              <div className="truncate text-[14px] text-ink">{r.label}</div>
              <div className="truncate text-2xs text-ink-muted">{r.where || r.slug}</div>
            </div>
            <div className="shrink-0 text-right">
              <ModelSelect
                ariaLabel={`Model for ${r.label}`}
                className="w-[12rem] max-w-full"
                value={r.source === 'route' ? r.model : ''}
                disabled={!superAdmin || busy === r.slug}
                onChange={id => change(r.slug, id)}
                options={[
                  { id: '', label: r.source === 'route' ? 'Default' : `${labelOf(r.model)} (${SOURCE_LABEL[r.source]})` },
                  ...options,
                ]}
              />
              <div className="mt-0.5 text-2xs text-ink-muted">
                {r.tier} tier · {r.model} · {SOURCE_LABEL[r.source]}
                {/* Its own line: appended, it pushed the row past a phone's edge. */}
                {r.upgraded_from && <div>moved up from {labelOf(r.upgraded_from)}</div>}
              </div>
            </div>
          </div>
        ))}
      </div>
      {!superAdmin && (
        <p className="mt-3 text-2xs text-ink-muted">Changing a route needs a super admin.</p>
      )}
    </section>
  )
}

// ---------------------------------------------------------------------------
// Spend (E4.1) — every model call Neo made, by engine / model / purpose.
// "agent" is a thread's own turns (the same number the cost badge sums);
// "api" is the one-shot engine; "external" is a non-Claude provider.
// ---------------------------------------------------------------------------

function SpendTable({ title, rows }: { title: string; rows: ModelSpend['by_engine'] }) {
  if (rows.length === 0) return null
  return (
    <div className="mt-3">
      <div className="text-2xs font-medium uppercase tracking-wide text-ink-muted">{title}</div>
      <div className="mt-1 divide-y divide-line">
        {rows.map(r => (
          <div key={r.key} className="flex items-center justify-between gap-3 py-1.5 text-[13px]">
            <span className="min-w-0 flex-1 truncate text-ink">{r.key}</span>
            <span className="shrink-0 tabular-nums text-ink-muted">
              {r.calls.toLocaleString()} calls
              {r.unpriced_calls > 0 && ` (${r.unpriced_calls} unpriced)`}
            </span>
            <span className="w-16 shrink-0 text-right tabular-nums text-ink">{fmtUSD(r.usd) || '$0'}</span>
          </div>
        ))}
      </div>
    </div>
  )
}

function ModelSpendSection() {
  const [days, setDays] = useState(7)
  const [spend, setSpend] = useState<ModelSpend | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const load = useCallback((signal?: AbortSignal) =>
    getModelSpend(days, signal).then(setSpend)
      .catch(e => { if (!signal?.aborted) setErr(e instanceof Error ? e.message : 'Could not load spend') }),
  [days])
  useEffect(() => {
    const ac = new AbortController()
    void load(ac.signal)
    return () => ac.abort()
  }, [load])
  useRefreshHandler(() => load())

  return (
    <section className="rounded-card border border-line bg-paper p-5">
      <div className="flex items-center justify-between gap-3">
        <h3 className="text-[15px] font-medium text-ink">Spend</h3>
        <select
          aria-label="Spend window"
          className="rounded-lg border border-line bg-paper px-2 py-1 text-[13px] text-ink"
          value={days}
          onChange={e => setDays(Number(e.target.value))}
        >
          <option value={1}>Last 24 hours</option>
          <option value={7}>Last 7 days</option>
          <option value={30}>Last 30 days</option>
        </select>
      </div>
      <p className="mt-1 text-[13px] text-ink-muted">
        Every model call Neo made, priced from the published rate card. A
        model with no rate on file is counted as unpriced rather than guessed.
      </p>
      {err && <p className="mt-2 text-2xs text-danger">{err}</p>}
      {spend && (
        <>
          <div className="mt-3 flex items-baseline gap-3">
            <span className="text-[22px] font-medium tabular-nums text-ink">{fmtUSD(spend.usd) || '$0'}</span>
            <span className="text-[13px] text-ink-muted">
              {spend.calls.toLocaleString()} calls
              {spend.unpriced_calls > 0 && `, ${spend.unpriced_calls.toLocaleString()} unpriced`}
              {' · '}{(spend.input_tokens + spend.output_tokens).toLocaleString()} tokens
            </span>
          </div>
          <SpendTable title="By engine" rows={spend.by_engine} />
          <SpendTable title="By model" rows={spend.by_model} />
          <SpendTable title="By purpose" rows={spend.by_purpose} />
          {spend.calls === 0 && (
            <p className="mt-3 text-2xs text-ink-muted">Nothing recorded in this window yet.</p>
          )}
        </>
      )}
    </section>
  )
}

// ---------------------------------------------------------------------------
// Members — the people list, roles, and inviting someone new.
// ---------------------------------------------------------------------------

export function OrgMembersPane() {
  const [members, setMembers] = useState<OrgMember[] | null>(null)
  const [removedStrays, setRemovedStrays] = useState<string[]>([])

  const [inviteEmail, setInviteEmail] = useState('')
  const [inviteRole, setInviteRole] = useState<'admin' | 'member'>('member')
  const [inviting, setInviting] = useState(false)
  const [inviteFlash, setInviteFlash] = useState<{ ok: boolean; msg: string } | null>(null)
  const [busy, setBusy] = useState<Record<string, boolean>>({})

  const fetchData = useCallback((signal?: AbortSignal) =>
    getOrgMembers(signal).then(m => {
      setMembers(m.members)
      setRemovedStrays(m.removed_strays ?? [])
    }), [])
  const { role, email: myEmail, error, setError } = useAdminPane(fetchData)
  const superAdmin = role === 'super_admin' || role === 'owner'

  const onInvite = async () => {
    const email = inviteEmail.trim().toLowerCase()
    if (!email || !email.includes('@')) {
      setInviteFlash({ ok: false, msg: 'Enter a valid email address.' })
      return
    }
    setInviting(true)
    setInviteFlash(null)
    try {
      const r = await inviteMember(email, inviteRole)
      setMembers(prev => {
        const rest = (prev ?? []).filter(m => m.email !== r.member.email)
        return [r.member, ...rest]
      })
      setInviteEmail('')
      // The server makes an outside address a guest unless a super admin asks.
      const asGuest = r.member.role === 'guest'
        ? ' They are a guest and see only what is shared with them. A super admin can change that.'
        : ''
      setInviteFlash({
        ok: true,
        msg: (r.email_sent
          ? `Invited ${email} — invite email sent.`
          : `Added ${email}. (Invite email couldn't be sent — share the link yourself.)`) + asGuest,
      })
    } catch (e) {
      setInviteFlash({ ok: false, msg: e instanceof Error ? e.message : 'Invite failed' })
    } finally {
      setInviting(false)
    }
  }

  const onRole = async (email: string, next: 'super_admin' | 'admin' | 'member' | 'guest') => {
    setBusy(b => ({ ...b, [email]: true }))
    try {
      const r = await setMemberRole(email, next)
      setMembers(prev => (prev ?? []).map(m => (m.email === email ? r.member : m)))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not change role')
    } finally {
      setBusy(b => ({ ...b, [email]: false }))
    }
  }

  const onRemove = async (email: string) => {
    if (!window.confirm(`Remove ${email} from the organization?`)) return
    setBusy(b => ({ ...b, [email]: true }))
    try {
      const { warning } = await removeMember(email)
      setError(warning ?? null)
      const stray = members?.find(m => m.email === email)?.stray_primary
      setMembers(prev => (prev ?? []).filter(m => m.email !== email))
      if (stray) setRemovedStrays(prev => [...prev, email])
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not remove member')
    } finally {
      setBusy(b => ({ ...b, [email]: false }))
    }
  }

  const onRestore = async (email: string) => {
    setBusy(b => ({ ...b, [email]: true }))
    try {
      await restoreStrayMember(email)
      await fetchData()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not put it back')
    } finally {
      setBusy(b => ({ ...b, [email]: false }))
    }
  }

  return (
    <PaneShell
      title="Members"
      blurb="Everyone with access to Neo — their roles, and inviting someone new."
      role={role} error={error}
    >
      {/* Invite */}
      <section className="rounded-card border border-line bg-paper p-5">
        <h3 className="text-[15px] font-medium text-ink">Invite someone</h3>
        <p className="mt-1 text-[13px] text-ink-muted">
          They'll get an email with a sign-in link and can access Neo right away.
        </p>
        <div className="mt-3 flex flex-col gap-2 sm:flex-row">
          <input
            type="email"
            value={inviteEmail}
            onChange={e => setInviteEmail(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter') onInvite() }}
            placeholder="name@company.com"
            className="min-w-0 flex-1 rounded-lg border border-line bg-canvas px-3 py-2 text-[14px] text-ink placeholder:text-ink-muted focus:border-line2 focus:outline-none"
          />
          <select
            value={inviteRole}
            onChange={e => setInviteRole(e.target.value as 'admin' | 'member')}
            className="rounded-lg border border-line bg-canvas px-3 py-2 text-[14px] text-ink focus:outline-none"
          >
            <option value="member">Member</option>
            <option value="admin">Admin</option>
          </select>
          <button
            type="button"
            onClick={onInvite}
            disabled={inviting}
            className={clsx(
              'inline-flex items-center justify-center gap-1.5 rounded-lg bg-ink px-4 py-2 text-[14px] font-medium text-paper transition',
              inviting ? 'opacity-60' : 'hover:brightness-110',
            )}
          >
            <PaperPlaneTilt size={15} weight="fill" />
            {inviting ? 'Inviting…' : 'Invite'}
          </button>
        </div>
        {inviteFlash && (
          <p className={clsx('mt-2 text-2xs', inviteFlash.ok ? 'text-green' : 'text-red')}>
            {inviteFlash.msg}
          </p>
        )}
      </section>

      {/* Members */}
      <section className="rounded-card border border-line bg-paper p-5">
        <h3 className="text-[15px] font-medium text-ink">
          Members {members ? <span className="text-ink-muted">· {members.length}</span> : null}
        </h3>
        {members === null ? (
          <p className="mt-4 text-[13px] text-ink-muted">Loading…</p>
        ) : members.length === 0 ? (
          <p className="mt-4 text-[13px] text-ink-muted">No members yet.</p>
        ) : (
          <ul className="mt-3 divide-y divide-line">
            {members.map(m => (
              <li key={m.email} className="flex items-center gap-3 py-3">
                <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-bubble text-xs font-semibold text-ink-soft">
                  {initialsOf(m.name || m.email)}
                </span>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="truncate text-[14px] font-medium text-ink">
                      {m.name || m.email}
                    </span>
                    {m.stray_primary && (
                      <span className="text-[12px] text-ink-muted">left by a test, never used</span>
                    )}
                    {!!myEmail && m.email.toLowerCase() === myEmail && (
                      <span className="rounded-pill bg-purple-soft px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-purple-deep">
                        You
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-2 text-[12px] text-ink-muted">
                    <span className="truncate">{m.email}</span>
                  </div>
                </div>

                {/* status */}
                <span className="hidden items-center gap-1.5 text-[12px] text-ink-muted sm:inline-flex">
                  <span
                    className={clsx(
                      'h-2 w-2 rounded-full',
                      m.status === 'active' ? 'bg-green' : 'bg-orange',
                    )}
                  />
                  {m.status === 'active' ? relTime(m.last_seen_at) : 'invited'}
                </span>

                {/* role */}
                {m.is_primary ? (
                  <span className={clsx('rounded-pill px-2 py-1 text-[11px] font-semibold', ROLE_STYLE.super_admin)}>
                    Super admin
                  </span>
                ) : (
                  <select
                    value={m.role === 'owner' ? 'super_admin' : m.role}
                    disabled={busy[m.email]}
                    onChange={e => onRole(m.email, e.target.value as 'super_admin' | 'admin' | 'member')}
                    className={clsx(
                      'rounded-pill px-2 py-1 text-[11px] font-semibold focus:outline-none',
                      ROLE_STYLE[m.role] ?? ROLE_STYLE.member,
                    )}
                  >
                    <option value="guest">guest</option>
                    <option value="member">member</option>
                    <option value="admin">admin</option>
                    <option value="super_admin">Super admin</option>
                  </select>
                )}

                {(superAdmin
                  ? !m.is_primary || m.stray_primary
                  : !m.is_primary && m.role !== 'super_admin' && m.role !== 'owner') && (
                  <button
                    type="button"
                    onClick={() => onRemove(m.email)}
                    disabled={busy[m.email]}
                    aria-label={`Remove ${m.email}`}
                    className="rounded-full p-1.5 text-ink-muted transition hover:bg-bubble hover:text-red"
                  >
                    <Trash size={15} weight="bold" />
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
        {superAdmin && removedStrays.map(email => (
          <p key={email} className="mt-3 text-[12px] text-ink-muted">
            Removed {email} (left by a test).{' '}
            <button
              type="button"
              onClick={() => onRestore(email)}
              disabled={busy[email]}
              className="underline hover:text-ink"
            >
              Put it back
            </button>
          </p>
        ))}
      </section>
    </PaneShell>
  )
}

// ---------------------------------------------------------------------------
// Access — who can sign in: the open-access toggle and allowed domains.
// ---------------------------------------------------------------------------

export function OrgAccessPane() {
  const [allowAll, setAllowAll] = useState(false)
  const [domains, setDomains] = useState<OrgDomain[]>([])
  const [newDomain, setNewDomain] = useState('')
  const [scratchMb, setScratchMb] = useState<number | null>(null)
  const [scratchDraft, setScratchDraft] = useState('')

  const fetchData = useCallback((signal?: AbortSignal) =>
    Promise.all([getOrgSettings(signal), getOrgDomains(signal)]).then(([s, d]) => {
      setAllowAll(s.allow_all_signins)
      setDomains(d.domains)
      const mb = s.app_scratch_max_mb ?? 256
      setScratchMb(mb)
      setScratchDraft(String(mb))
    }), [])
  const { role, error, setError } = useAdminPane(fetchData)
  const superAdmin = role === 'super_admin' || role === 'owner'

  const onSaveScratch = async () => {
    const n = Number(scratchDraft.trim())
    if (!Number.isInteger(n) || n < 64 || n > 4096) {
      setError('App scratch space must be a whole number of MB between 64 and 4096')
      return
    }
    try {
      const s = await setOrgAppScratchMaxMb(n)
      setScratchMb(s.app_scratch_max_mb ?? n)
      setScratchDraft(String(s.app_scratch_max_mb ?? n))
      setError(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not update app scratch space')
    }
  }

  const onToggleAllowAll = async () => {
    const next = !allowAll
    setAllowAll(next) // optimistic
    try {
      const s = await setOrgAllowAll(next)
      setAllowAll(s.allow_all_signins)
    } catch (e) {
      setAllowAll(!next) // rollback
      setError(e instanceof Error ? e.message : 'Could not update access')
    }
  }

  const onAddDomain = async () => {
    const d = newDomain.trim().toLowerCase().replace(/^@/, '')
    if (!d || !d.includes('.')) return
    try {
      const r = await addOrgDomain(d)
      setDomains(r.domains)
      setNewDomain('')
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not add domain')
    }
  }

  const onRemoveDomain = async (domain: string) => {
    try {
      const r = await removeOrgDomain(domain)
      setDomains(r.domains)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not remove domain')
    }
  }

  return (
    <PaneShell
      title="Access"
      blurb="Who can sign in to Neo: open registration and whole-domain access. Plus the app scratch-space cap."
      role={role} error={error}
    >
      {/* Open access toggle */}
      <section className="rounded-card border border-line bg-paper p-5">
        <div className="flex items-start justify-between gap-4">
          <div className="min-w-0">
            <h3 className="text-[15px] font-medium text-ink">Open access</h3>
            <p className="mt-1 text-[13px] text-ink-muted">
              Anyone who signs in with Google or Microsoft gets in as a member.
              Handy for testing onboarding — turn it off once you're done.
            </p>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={allowAll}
            onClick={onToggleAllowAll}
            className={clsx(
              'relative mt-0.5 inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors',
              allowAll ? 'bg-echo' : 'bg-line2',
            )}
          >
            <span
              className={clsx(
                'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
                allowAll ? 'translate-x-6' : 'translate-x-1',
              )}
            />
          </button>
        </div>
        {allowAll && (
          <p className="mt-3 rounded-lg bg-orange-soft/50 px-3 py-2 text-2xs font-medium text-orange-deep">
            Open access is ON — any account that signs in is admitted.
          </p>
        )}
      </section>

      {/* Allowed domains */}
      <section className="rounded-card border border-line bg-paper p-5">
        <h3 className="text-[15px] font-medium text-ink">Allowed domains</h3>
        <p className="mt-1 text-[13px] text-ink-muted">
          Anyone with an email at these domains can sign in. Use with care —
          a public domain like <code className="rounded bg-bubble px-1">gmail.com</code> would
          let anyone in.
        </p>
        <div className="mt-3 flex gap-2">
          <input
            type="text"
            value={newDomain}
            onChange={e => setNewDomain(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter') onAddDomain() }}
            placeholder="company.com"
            className="min-w-0 flex-1 rounded-lg border border-line bg-canvas px-3 py-2 text-[14px] text-ink placeholder:text-ink-muted focus:border-line2 focus:outline-none"
          />
          <button
            type="button"
            onClick={onAddDomain}
            className="inline-flex items-center gap-1.5 rounded-lg border border-line px-3 py-2 text-[14px] font-medium text-ink transition hover:bg-bubble"
          >
            <Plus size={15} weight="bold" /> Add
          </button>
        </div>
        {domains.length > 0 && (
          <ul className="mt-3 flex flex-wrap gap-2">
            {domains.map(d => (
              <li
                key={d.domain}
                className="inline-flex items-center gap-1.5 rounded-pill border border-line bg-canvas py-1 pl-3 pr-1.5 text-[13px] text-ink"
              >
                <Globe size={13} weight="bold" className="text-ink-muted" />
                {d.domain}
                <button
                  type="button"
                  onClick={() => onRemoveDomain(d.domain)}
                  aria-label={`Remove ${d.domain}`}
                  className="rounded-full p-0.5 text-ink-muted transition hover:bg-bubble hover:text-red"
                >
                  <Trash size={12} weight="bold" />
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>

      {superAdmin && <GuestLinksSection onError={setError} />}
      <SafeDefaultsSection superAdmin={superAdmin} />

      {/* App scratch space — host memory, so super admin only */}
      <section className="rounded-card border border-line bg-paper p-5">
        <h3 className="text-[15px] font-medium text-ink">App scratch space</h3>
        <p className="mt-1 text-[13px] text-ink-muted">
          The most each writable scratch folder of a private-network app may
          hold. Scratch lives in memory and every folder gets its own
          allowance, so this cap protects the server's RAM.
        </p>
        <div className="mt-3 flex items-center gap-2">
          <input
            type="number"
            min={64}
            max={4096}
            step={64}
            value={scratchDraft}
            disabled={!superAdmin}
            onChange={e => setScratchDraft(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter') onSaveScratch() }}
            aria-label="App scratch space (MB)"
            className="w-28 rounded-lg border border-line bg-canvas px-3 py-2 text-[14px] text-ink focus:border-line2 focus:outline-none disabled:opacity-60"
          />
          <span className="text-[13px] text-ink-muted">MB per folder</span>
          {superAdmin && scratchMb !== null && scratchDraft !== String(scratchMb) && (
            <button
              type="button"
              onClick={onSaveScratch}
              className="ml-auto inline-flex items-center gap-1.5 rounded-lg border border-line px-3 py-2 text-[14px] font-medium text-ink transition hover:bg-bubble"
            >
              Save
            </button>
          )}
        </div>
        {!superAdmin && (
          <p className="mt-2 text-2xs text-ink-muted">Only a super admin can change this.</p>
        )}
      </section>
    </PaneShell>
  )
}

/** Guest links: share invites carry a signed, read-only link for
 *  people with no account. Off by default; super admin only. */
function GuestLinksSection({ onError }: { onError: (e: string | null) => void }) {
  const [on, setOn] = useState<boolean | null>(null)
  useEffect(() => {
    const ac = new AbortController()
    getGuestLinksEnabled(ac.signal).then(setOn).catch(() => {})
    return () => ac.abort()
  }, [])
  const toggle = async () => {
    if (on === null) return
    const next = !on
    setOn(next)
    try {
      setOn(await setGuestLinksEnabled(next))
    } catch (e) {
      setOn(!next)
      onError(e instanceof Error ? e.message : 'Could not update guest links')
    }
  }
  return (
    <section className="rounded-card border border-line bg-paper p-5">
      <div className="flex items-start justify-between gap-4">
        <div className="min-w-0">
          <h3 className="text-[15px] font-medium text-ink">Guest links</h3>
          <p className="mt-1 text-[13px] text-ink-muted">
            When you share a thread, the invite email also carries a private
            link that opens just that thread, read-only, without an account.
            The person confirms a code sent to the invited address on each new
            device. Removing someone from the thread turns their link off.
          </p>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={!!on}
          aria-label="Guest links"
          disabled={on === null}
          onClick={toggle}
          className={clsx(
            'relative mt-0.5 inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors disabled:opacity-50',
            on ? 'bg-echo' : 'bg-line2',
          )}
        >
          <span
            className={clsx(
              'inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform',
              on ? 'translate-x-6' : 'translate-x-1',
            )}
          />
        </button>
      </div>
    </section>
  )
}

// ---------------------------------------------------------------------------
// Approvals — per-channel Teams approval holds.
// ---------------------------------------------------------------------------

export function OrgApprovalsPane() {
  const [teamsChannels, setTeamsChannels] = useState<TeamsChannel[]>([])

  const fetchData = useCallback((signal?: AbortSignal) =>
    getTeamsChannels(signal).then(t => { setTeamsChannels(t.channels) }), [])
  const { role, error, setError, load } = useAdminPane(fetchData)

  const onToggleTeams = async (
    cid: string,
    key: 'require_approval' | 'deliver_link' | 'deliver_card',
    value: boolean,
  ) => {
    setTeamsChannels(prev =>
      prev.map(c => (c.conversation_id === cid ? { ...c, [key]: value } : c)),
    ) // optimistic
    try {
      const r = await setTeamsChannel(cid, { [key]: value })
      setTeamsChannels(prev => prev.map(c => (c.conversation_id === cid ? r.channel : c)))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not update channel')
      load() // rollback to server truth
    }
  }

  return (
    <PaneShell
      title="Approvals"
      blurb="Hold Neo's outbound group messages for a human tap before they post."
      role={role} error={error}
    >
      <section className="rounded-card border border-line bg-paper p-5">
        <div className="flex items-center gap-2">
          <MicrosoftTeamsLogo size={18} weight="duotone" className="text-blue" />
          <h3 className="text-[15px] font-medium text-ink">Teams approvals</h3>
        </div>
        <p className="mt-1 text-[13px] text-ink-muted">
          When Neo would <b>send or commit</b> something on your behalf in a
          Teams group, hold it for your approval before it posts. Plain
          answers post normally. Pick how you're asked — an approve/deny link
          (Slack DM) and/or an in-app card — per channel.
          The <b>Default</b> row applies to channels you haven't set individually.
        </p>
        <div className="mt-3 overflow-x-auto">
          <table className="w-full min-w-[30rem] text-[13px]">
            <thead>
              <tr className="text-2xs uppercase tracking-wide text-ink-muted">
                <th className="py-1 text-left font-medium">Channel</th>
                <th className="py-1 text-center font-medium">Require approval</th>
                <th className="py-1 text-center font-medium">Link</th>
                <th className="py-1 text-center font-medium">Card</th>
              </tr>
            </thead>
            <tbody>
              {teamsChannels.map(ch => {
                const isDefault = ch.conversation_id === '*'
                const cb = (
                  key: 'require_approval' | 'deliver_link' | 'deliver_card',
                  disabled = false,
                ) => (
                  <input
                    type="checkbox"
                    checked={ch[key]}
                    disabled={disabled}
                    onChange={e => onToggleTeams(ch.conversation_id, key, e.target.checked)}
                    className="h-4 w-4 cursor-pointer accent-echo disabled:opacity-40"
                    aria-label={key}
                  />
                )
                return (
                  <tr key={ch.conversation_id} className="border-t border-line">
                    <td className="py-2 pr-2">
                      <span className={clsx('text-ink', isDefault && 'font-medium')}>
                        {ch.name || ch.conversation_id}
                      </span>
                      {isDefault && (
                        <span className="ml-1 text-2xs text-ink-muted">(fallback)</span>
                      )}
                    </td>
                    <td className="py-2 text-center">{cb('require_approval')}</td>
                    {/* delivery only matters when approval is required */}
                    <td className="py-2 text-center">{cb('deliver_link', !ch.require_approval)}</td>
                    <td className="py-2 text-center">{cb('deliver_card', !ch.require_approval)}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
        {teamsChannels.length <= 1 && (
          <p className="mt-2 text-2xs text-ink-muted">
            Individual channels appear here after Neo is @mentioned in them.
          </p>
        )}
      </section>
    </PaneShell>
  )
}


// ---------------------------------------------------------------------------
// Groups — named sets of people, shareable as one unit.
// ---------------------------------------------------------------------------
//
// "Admins can create groups and add users to groups? Then
// we can share with either individuals or groups". Membership resolves LIVE
// at every access check, so joining a group grants what is shared with it and
// leaving revokes the lot. People are added with the SAME typeahead threads
// use (ContactPillInput) — one add-a-person UX everywhere. Groups are not
// offered on task share lists yet, by the same request.

export function OrgGroupsPane() {
  const [groups, setGroups] = useState<OrgGroup[]>([])
  const [members, setMembers] = useState<Record<number, string[]>>({})
  const [openId, setOpenId] = useState<number | null>(null)
  const [newName, setNewName] = useState('')
  const [renamingId, setRenamingId] = useState<number | null>(null)
  const [renameDraft, setRenameDraft] = useState('')
  const [confirmDeleteId, setConfirmDeleteId] = useState<number | null>(null)
  const [busy, setBusy] = useState(false)

  const fetchData = useCallback((signal?: AbortSignal) =>
    listOrgGroups(signal).then(gs => { setGroups(gs) }), [])
  const { role, error, setError, load } = useAdminPane(fetchData)

  const openGroup = (id: number) => {
    setOpenId(cur => (cur === id ? null : id))
    if (members[id] === undefined) {
      getOrgGroup(id).then(g => {
        if (g) setMembers(m => ({ ...m, [id]: g.members ?? [] }))
      })
    }
  }

  const act = async (fn: () => Promise<{ ok?: boolean; error?: string }>) => {
    if (busy) return
    setBusy(true)
    try {
      const r = await fn()
      if (!r.ok) setError(r.error || 'That didn’t work.')
      else setError(null)
    } finally {
      setBusy(false)
    }
  }

  return (
    <PaneShell
      title="Groups"
      blurb="Teams of people you can share with as one unit — apps today, more surfaces later. Membership applies live: joining a group grants what’s shared with it, leaving revokes it."
      role={role}
      error={error}
    >
      {/* create */}
      <div className="flex items-center gap-2">
        <input
          value={newName}
          onChange={e => setNewName(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter' && newName.trim()) document.getElementById('grp-create')?.click() }}
          placeholder="New group name — e.g. Hiring team"
          aria-label="New group name"
          className="w-64 rounded-card border border-line bg-paper px-3 py-1.5 text-[13px] text-ink placeholder:text-ink-muted/60 focus:outline-none focus:ring-1 focus:ring-echo/40"
        />
        <AccentButton accent="echo-deep" className="gap-1 px-3 text-[13px]" id="grp-create"
          disabled={busy || !newName.trim()}
          onClick={() => act(async () => {
            const r = await createOrgGroup(newName.trim())
            if (r.ok) { setNewName(''); await load() }
            return r
          })}>
          <Plus size={13} weight="bold" /> Create group
        </AccentButton>
      </div>

      {groups.length === 0 ? (
        <p className="text-[13px] text-ink-muted">
          No groups yet. Create one, add people, then share an app with the
          whole group at once.
        </p>
      ) : (
        <ul className="flex flex-col gap-2">
          {groups.map(g => {
            const isOpen = openId === g.id
            const mem = members[g.id]
            return (
              <li key={g.id} className="rounded-card border border-line bg-surface">
                <div className="flex items-center gap-3 px-3 py-2">
                  <button
                    type="button"
                    onClick={() => openGroup(g.id)}
                    className="flex min-w-0 flex-1 items-center gap-2 text-left"
                  >
                    <span className="grid size-7 shrink-0 place-items-center rounded-full bg-bubble text-2xs font-semibold text-ink-soft">
                      {initialsOf(g.name)}
                    </span>
                    {renamingId === g.id ? (
                      <input
                        value={renameDraft}
                        autoFocus
                        onClick={e => e.stopPropagation()}
                        onChange={e => setRenameDraft(e.target.value)}
                        onKeyDown={e => {
                          if (e.key === 'Enter' && renameDraft.trim()) {
                            act(async () => {
                              const r = await renameOrgGroup(g.id, renameDraft.trim())
                              if (r.ok) { setRenamingId(null); await load() }
                              return r
                            })
                          }
                          if (e.key === 'Escape') setRenamingId(null)
                        }}
                        className="w-48 rounded-card border border-line bg-paper px-2 py-1 text-[13px] text-ink focus:outline-none focus:ring-1 focus:ring-echo/40"
                      />
                    ) : (
                      <span className="truncate text-[14px] font-medium text-ink">{g.name}</span>
                    )}
                    <span className="text-2xs tnum text-ink-muted">
                      {(mem ? mem.length : g.member_count) ?? 0} {((mem ? mem.length : g.member_count) ?? 0) === 1 ? 'person' : 'people'}
                    </span>
                  </button>
                  <button
                    type="button"
                    aria-label={`Rename ${g.name}`}
                    onClick={() => { setRenamingId(g.id); setRenameDraft(g.name) }}
                    className="text-2xs text-ink-muted underline decoration-dotted hover:text-ink"
                  >
                    rename
                  </button>
                  {confirmDeleteId === g.id ? (
                    <span className="flex items-center gap-1.5">
                      <span className="text-2xs text-red">Delete? Its shares go too.</span>
                      <AccentButton accent="red" size="xs" className="px-2 py-0.5" disabled={busy}
                        onClick={() => act(async () => {
                          const r = await deleteOrgGroup(g.id)
                          if (r.ok) { setConfirmDeleteId(null); await load() }
                          return r
                        })}>
                        Delete
                      </AccentButton>
                      <button
                        type="button"
                        onClick={() => setConfirmDeleteId(null)}
                        className="text-2xs text-ink-muted hover:text-ink"
                      >
                        Keep
                      </button>
                    </span>
                  ) : (
                    <button
                      type="button"
                      aria-label={`Delete ${g.name}`}
                      onClick={() => setConfirmDeleteId(g.id)}
                      className="text-ink-muted hover:text-red"
                    >
                      <Trash size={14} />
                    </button>
                  )}
                </div>

                {isOpen && (
                  <div className="border-t border-line px-3 py-2.5">
                    {mem === undefined ? (
                      <p className="text-2xs text-ink-muted">Loading members…</p>
                    ) : (
                      <div className="flex flex-wrap items-center gap-1.5">
                        {mem.length === 0 && (
                          <span className="text-2xs text-ink-muted/70">nobody yet</span>
                        )}
                        {mem.map(email => (
                          <span
                            key={email}
                            className="inline-flex items-center gap-1 rounded-pill border border-line bg-paper px-2 py-0.5 text-2xs text-ink-soft"
                          >
                            {email}
                            <button
                              type="button"
                              disabled={busy}
                              aria-label={`Remove ${email} from ${g.name}`}
                              onClick={() => act(async () => {
                                const r = await removeOrgGroupMember(g.id, email)
                                if (r.ok && r.group) {
                                  setMembers(m => ({ ...m, [g.id]: r.group?.members ?? [] }))
                                  await load()
                                }
                                return r
                              })}
                              className="text-ink-muted hover:text-red disabled:opacity-50"
                            >
                              ×
                            </button>
                          </span>
                        ))}
                        <span className="w-52">
                          <ContactPillInput
                            value={[]}
                            onChange={next => {
                              const email = (next[next.length - 1] ?? '').trim().toLowerCase()
                              if (!email.includes('@')) return
                              act(async () => {
                                const r = await addOrgGroupMember(g.id, email)
                                if (r.ok && r.group) {
                                  setMembers(m => ({ ...m, [g.id]: r.group?.members ?? [] }))
                                  await load()
                                }
                                return r
                              })
                            }}
                            placeholder="Add a person…"
                            ariaLabel={`Add a person to ${g.name}`}
                          />
                        </span>
                      </div>
                    )}
                  </div>
                )}
              </li>
            )
          })}
        </ul>
      )}
    </PaneShell>
  )
}
