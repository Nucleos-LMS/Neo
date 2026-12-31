import { useEffect, useState } from 'react'
import clsx from 'clsx'
import { AccentButton } from '../components/ui'
import { Brain, CaretDown, CaretLeft, PencilSimple } from '@phosphor-icons/react'
import { useRefreshHandler } from '../lib/refresh'
import { Link } from 'react-router-dom'
import { getSkills, toggleSkill, updateSkill, type Skill } from '../lib/api'
import { TopBar, TOP_BAR_LEAD_LINK } from '../components/TopBar'

/**
 * Skills surface (B3). Shows what Neo knows about you — its per-user
 * behavior memory (skills_loader). Each card surfaces the skill's scope, the
 * surfaces it applies to, and its rule body, plus an on/off toggle that
 * drops the skill from (or restores it to) Neo's spawn prompt. The toggle
 * is optimistic: we flip the card immediately, then reload on settle and
 * surface an inline error if the write failed.
 */

const SURFACE_STYLE: Record<string, { color: string; bg: string }> = {
  slack: { color: 'text-purple-deep', bg: 'bg-purple-soft' },
  voice: { color: 'text-orange-deep', bg: 'bg-orange-soft' },
  email: { color: 'text-blue-deep', bg: 'bg-blue-soft' },
  '*': { color: 'text-ink-soft', bg: 'bg-bubble' },
}

function surfaceStyle(key: string) {
  return SURFACE_STYLE[key.toLowerCase()] ?? { color: 'text-ink-soft', bg: 'bg-bubble' }
}

export function SkillsPage() {
  const [skills, setSkills] = useState<Skill[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [open, setOpen] = useState<Record<string, boolean>>({})
  // Per-skill: in-flight toggle (disables the switch) + last toggle error.
  const [pending, setPending] = useState<Record<string, boolean>>({})
  const [toggleError, setToggleError] = useState<Record<string, string>>({})
  // Per-skill inline editor: which card is in edit mode + its draft text.
  const [editing, setEditing] = useState<Record<string, string>>({})
  const [saving, setSaving] = useState<Record<string, boolean>>({})

  function startEdit(skill: Skill) {
    setEditing(e => ({ ...e, [skill.name]: skill.body }))
    setOpen(o => ({ ...o, [skill.name]: true }))
  }

  function cancelEdit(name: string) {
    setEditing(e => {
      const { [name]: _removed, ...rest } = e
      return rest
    })
  }

  function saveEdit(skill: Skill) {
    const draft = editing[skill.name]
    if (draft == null || saving[skill.name]) return
    if (!draft.trim()) return
    setSaving(s => ({ ...s, [skill.name]: true }))
    setToggleError(e => {
      const { [skill.name]: _removed, ...rest } = e
      return rest
    })
    updateSkill(skill.name, { body: draft })
      .then(() => {
        cancelEdit(skill.name)
        return load()
      })
      .catch(err => {
        setToggleError(e => ({
          ...e,
          [skill.name]: err instanceof Error ? err.message : 'Save failed',
        }))
      })
      .finally(() => {
        setSaving(s => {
          const { [skill.name]: _removed, ...rest } = s
          return rest
        })
      })
  }

  function load(signal?: AbortSignal) {
    return getSkills(signal)
      .then(r => setSkills(r.skills ?? []))
      .catch(e => {
        if (signal?.aborted) return
        setError(e instanceof Error ? e.message : 'Failed to load skills')
      })
  }

  useEffect(() => {
    const ctrl = new AbortController()
    load(ctrl.signal)
    return () => ctrl.abort()
  }, [])

  useRefreshHandler(() => load())

  function onToggle(skill: Skill) {
    if (pending[skill.name]) return
    const nextDisabled = !skill.disabled_by_user
    // Clear any stale error and mark in-flight.
    setToggleError(e => {
      const { [skill.name]: _removed, ...rest } = e
      return rest
    })
    setPending(p => ({ ...p, [skill.name]: true }))
    // Optimistic: flip enabled + disabled_by_user on the card now.
    setSkills(list =>
      list?.map(s =>
        s.name === skill.name
          ? { ...s, disabled_by_user: nextDisabled, enabled: !nextDisabled }
          : s,
      ) ?? list,
    )

    toggleSkill(skill.name, nextDisabled)
      .then(() => load())
      .catch(err => {
        // Roll back the optimistic flip and surface the failure inline.
        setSkills(list =>
          list?.map(s =>
            s.name === skill.name
              ? { ...s, disabled_by_user: skill.disabled_by_user, enabled: skill.enabled }
              : s,
          ) ?? list,
        )
        setToggleError(e => ({
          ...e,
          [skill.name]: err instanceof Error ? err.message : 'Toggle failed',
        }))
      })
      .finally(() => {
        setPending(p => {
          const { [skill.name]: _removed, ...rest } = p
          return rest
        })
      })
  }

  return (
    <main className="min-h-app bg-canvas text-ink">
      <TopBar
        title="Skills"
        // Skills is a built-in app: it opens from the Apps
        // grid, so the way out goes back there.
        lead={
          <Link to="/apps" className={TOP_BAR_LEAD_LINK} aria-label="Back to Apps">
            <CaretLeft size={17} />
          </Link>
        }
        meta={
          skills &&
          `${skills.filter(s => s.enabled).length}${skills.filter(s => s.enabled).length === 1 ? ' skill' : ' skills'} on`
        }
      />

      {error ? (
        <div className="mx-auto max-w-[64rem] px-4 py-16 text-center sm:px-8">
          <p className="text-[15px] font-medium text-ink">Couldn't load skills</p>
          <p className="mt-1 text-[13px] text-ink-muted">{error}</p>
        </div>
      ) : !skills ? (
        <div className="mx-auto max-w-[64rem] px-4 py-16 text-center text-[13px] text-ink-muted sm:px-8">
          Loading…
        </div>
      ) : skills.length === 0 ? (
        <div className="mx-auto max-w-[64rem] px-4 py-16 text-center sm:px-8">
          <p className="text-[15px] font-medium text-ink">No skills yet</p>
          <p className="mt-1 text-[13px] text-ink-muted">
            Tell Neo to remember how you like things done and they'll show up here.
          </p>
        </div>
      ) : (
        <>
        <h2 className="mx-auto max-w-[64rem] px-4 pt-5 text-[13px] font-medium uppercase tracking-wide text-ink-muted sm:px-8">
          Skills
        </h2>
        <ul className="mx-auto flex max-w-[64rem] flex-col gap-3 px-4 py-3 sm:px-8">
          {skills.map(skill => {
            const isOpen = open[skill.name]
            const isPending = pending[skill.name]
            const tErr = toggleError[skill.name]
            return (
              <li
                key={skill.name}
                className={clsx(
                  'rounded-2xl border border-line bg-surface p-4 transition',
                  !skill.enabled && 'opacity-55',
                )}
              >
                <div className="flex items-start gap-3">
                  <button
                    type="button"
                    onClick={() => setOpen(o => ({ ...o, [skill.name]: !o[skill.name] }))}
                    className="flex min-w-0 flex-1 items-start gap-3 text-left"
                  >
                    <span className="mt-0.5 grid size-8 shrink-0 place-items-center rounded-xl bg-bubble text-ink-soft">
                      <Brain size={17} weight="duotone" />
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="flex flex-wrap items-center gap-2">
                        <span className="text-[15px] font-medium text-ink">{skill.title}</span>
                        <span
                          className={clsx(
                            'rounded-full px-2 py-0.5 text-2xs font-medium',
                            skill.scope === 'user'
                              ? 'bg-green-soft text-green-deep'
                              : 'bg-bubble text-ink-soft',
                          )}
                        >
                          {skill.scope === 'user' ? 'personal' : 'global'}
                        </span>
                        {!skill.enabled && (
                          <span className="rounded-full bg-bubble px-2 py-0.5 text-2xs font-medium text-ink-muted">
                            off
                          </span>
                        )}
                      </span>
                      {skill.summary && (
                        <span className="mt-1 block text-[13px] leading-snug text-ink-soft">
                          {skill.summary}
                        </span>
                      )}
                      {skill.applies_to.length > 0 && (
                        <span className="mt-2 flex flex-wrap gap-1.5">
                          {skill.applies_to.map(s => {
                            const st = surfaceStyle(s)
                            return (
                              <span
                                key={s}
                                className={clsx('rounded-full px-2 py-0.5 text-2xs font-medium', st.bg, st.color)}
                              >
                                {s === '*' ? 'everywhere' : s}
                              </span>
                            )
                          })}
                        </span>
                      )}
                    </span>
                  </button>

                  <div className="flex shrink-0 items-center gap-2">
                    <button
                      type="button"
                      onClick={() => startEdit(skill)}
                      aria-label={`Edit ${skill.title}`}
                      className="grid place-items-center rounded-pill p-1 text-ink-muted transition-colors hover:text-ink"
                    >
                      <PencilSimple size={15} weight="bold" />
                    </button>
                    <button
                      type="button"
                      role="switch"
                      aria-checked={!skill.disabled_by_user}
                      aria-label={`${skill.disabled_by_user ? 'Enable' : 'Disable'} ${skill.title}`}
                      disabled={isPending}
                      onClick={() => onToggle(skill)}
                      className={clsx(
                        'relative inline-flex h-5 w-9 shrink-0 items-center rounded-full transition',
                        skill.disabled_by_user ? 'bg-bubble' : 'bg-green',
                        isPending ? 'opacity-50' : 'cursor-pointer',
                      )}
                    >
                      <span
                        className={clsx(
                          'inline-block size-4 transform rounded-full bg-surface shadow-sm transition',
                          skill.disabled_by_user ? 'translate-x-0.5' : 'translate-x-[1.125rem]',
                        )}
                      />
                    </button>
                    <button
                      type="button"
                      onClick={() => setOpen(o => ({ ...o, [skill.name]: !o[skill.name] }))}
                      aria-label={isOpen ? 'Collapse skill' : 'Expand skill'}
                      className="grid place-items-center"
                    >
                      <CaretDown
                        size={16}
                        className={clsx('shrink-0 text-ink-muted transition', isOpen && 'rotate-180')}
                      />
                    </button>
                  </div>
                </div>

                {tErr && (
                  <p className="mt-2 text-2xs font-medium text-red">{tErr}</p>
                )}

                {isOpen && editing[skill.name] == null && (
                  <>
                    <pre className="mt-3 whitespace-pre-wrap rounded-xl bg-bubble p-3 font-mono text-2xs leading-relaxed text-ink-soft">
                      {skill.body}
                    </pre>
                    <button
                      type="button"
                      onClick={() => startEdit(skill)}
                      className="mt-2 rounded-pill border border-line px-3 py-1.5 text-2xs font-semibold text-ink-soft transition-colors hover:text-ink"
                    >
                      Edit
                    </button>
                  </>
                )}

                {isOpen && editing[skill.name] != null && (
                  <div className="mt-3">
                    <textarea
                      value={editing[skill.name]}
                      onChange={e =>
                        setEditing(ed => ({ ...ed, [skill.name]: e.target.value }))
                      }
                      spellCheck={false}
                      className="h-72 w-full resize-y rounded-xl border border-line bg-bubble p-3 font-mono text-2xs leading-relaxed text-ink outline-none focus:border-blue"
                    />
                    <div className="mt-2 flex items-center gap-2">
                      <AccentButton className="px-3.5" disabled={saving[skill.name] || !editing[skill.name]?.trim()}
                        onClick={() => saveEdit(skill)}>
                        {saving[skill.name] ? 'Saving…' : 'Save'}
                      </AccentButton>
                      <button
                        type="button"
                        disabled={saving[skill.name]}
                        onClick={() => cancelEdit(skill.name)}
                        className="rounded-pill border border-line px-3.5 py-1.5 text-2xs font-semibold text-ink-soft"
                      >
                        Cancel
                      </button>
                      <span className="text-2xs text-ink-muted">
                        Changes apply to Neo's next run.
                      </span>
                    </div>
                  </div>
                )}
              </li>
            )
          })}
        </ul>
        </>
      )}
    </main>
  )
}
