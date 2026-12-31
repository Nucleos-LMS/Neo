import { useState } from 'react'
import clsx from 'clsx'
import { AccentButton } from '../components/ui'
import {
  MagnifyingGlass,
  CheckCircle,
  X as XIcon,
  ShieldCheck,
  UsersThree,
  Plus,
} from '@phosphor-icons/react'
import { PEOPLE, SELF, type Person } from '../lib/people'
import { TaskHeader } from '../components/TaskHeader'
import { Avatar } from '../components/Avatar'

const TENANT_ROSTER: Person[] = [
  PEOPLE.morgan,
  PEOPLE.riley,
  PEOPLE.jordan,
  PEOPLE.casey,
  PEOPLE.sam,
]

type Role = 'owner' | 'participant' | 'observer'

type Member = { person: Person; role: Role; addedBy?: Person }

export function D9_InviteFlow() {
  const [members, setMembers] = useState<Member[]>([
    { person: SELF, role: 'owner' },
    { person: PEOPLE.morgan, role: 'participant', addedBy: SELF },
  ])
  const [query, setQuery] = useState('')

  const present = new Set(members.map(m => m.person.id))
  const candidates = TENANT_ROSTER.filter(
    p => !present.has(p.id) && p.name.toLowerCase().includes(query.toLowerCase()),
  )

  return (
    <main className="min-h-dvh bg-canvas text-ink">
      <TaskHeader
        taskNumber={1162}
        title="Acme Q3 RFP — collaborative review · Participants"
        status="pending"
        source="vulcan"
        participants={members.map(m => m.person)}
      />

      <div className="mx-auto max-w-[40rem] px-4 py-6 sm:px-8 scene-reveal">
        {/* Section: current members */}
        <section>
          <div className="mb-3 flex items-baseline justify-between">
            <h2 className="text-2xs uppercase tracking-[0.18em] text-ink-muted">
              On this task
            </h2>
            <span className="text-2xs text-ink-muted tnum">
              {members.length} {members.length === 1 ? 'member' : 'members'}
            </span>
          </div>

          <ul className="overflow-hidden rounded-card border border-line bg-paper">
            {members.map((m, i) => (
              <li
                key={m.person.id}
                className={clsx(
                  'flex items-center gap-3 px-4 py-3',
                  i < members.length - 1 && 'border-b border-line',
                )}
              >
                <Avatar person={m.person} size="md" />
                <div className="flex-1 min-w-0">
                  <p className="truncate font-medium text-ink">
                    {m.person.name}{' '}
                    {m.person.id === SELF.id && (
                      <span className="text-ink-muted">(you)</span>
                    )}
                  </p>
                  <p className="truncate text-2xs text-ink-muted">
                    {m.person.email}
                    {m.addedBy && (
                      <>
                        {' · '}added by {m.addedBy.name}
                      </>
                    )}
                  </p>
                </div>
                <RolePill role={m.role} />
                {m.role !== 'owner' && (
                  <button
                    type="button"
                    aria-label={`Remove ${m.person.name}`}
                    onClick={() =>
                      setMembers(ms => ms.filter(x => x.person.id !== m.person.id))
                    }
                    className="rounded-pill p-1.5 text-ink-muted hover:bg-red-soft hover:text-red-deep focus:outline-none focus-visible:ring-2 focus-visible:ring-red"
                  >
                    <XIcon size={14} weight="bold" />
                  </button>
                )}
              </li>
            ))}
          </ul>
        </section>

        {/* Section: invite */}
        <section className="mt-10">
          <div className="mb-3 flex items-baseline justify-between">
            <h2 className="text-2xs uppercase tracking-[0.18em] text-ink-muted">
              Invite someone
            </h2>
            <span className="inline-flex items-center gap-1 text-2xs text-ink-muted">
              <ShieldCheck size={11} weight="duotone" className="text-green" />
              tenant-scoped
            </span>
          </div>

          <div className="rounded-card border border-line bg-paper">
            <div className="relative border-b border-line px-3 py-2">
              <MagnifyingGlass
                size={14}
                weight="bold"
                className="absolute left-3 top-1/2 -translate-y-1/2 text-ink-muted"
                aria-hidden="true"
              />
              <input
                type="text"
                value={query}
                onChange={e => setQuery(e.target.value)}
                placeholder="Name or email at your tenant…"
                className="w-full bg-transparent pl-6 pr-2 text-[14px] placeholder:text-ink-muted focus:outline-none"
              />
            </div>

            {candidates.length === 0 ? (
              <p className="px-4 py-6 text-center text-[13px] text-ink-muted">
                No one matches that search. Cross-tenant invites aren't allowed.
              </p>
            ) : (
              <ul>
                {candidates.map(p => (
                  <li
                    key={p.id}
                    className="flex items-center gap-3 border-b border-line px-3 py-2 last:border-b-0"
                  >
                    <Avatar person={p} size="sm" />
                    <div className="flex-1 min-w-0">
                      <p className="truncate text-[14px] font-medium text-ink">{p.name}</p>
                      <p className="truncate text-2xs text-ink-muted">{p.email}</p>
                    </div>
                    <AccentButton weight="medium" uppercase className="gap-1 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue focus-visible:ring-offset-2 focus-visible:ring-offset-paper" onClick={() =>
                        setMembers(ms => [
                          ...ms,
                          { person: p, role: 'participant', addedBy: SELF },
                        ])
                      }>
                      <Plus size={11} weight="bold" />
                      Invite
                    </AccentButton>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </section>

        {/* Section: sensitivity policy reminder */}
        <section className="mt-10 mb-12 flex items-start gap-3 rounded-card border border-line bg-bubble/40 px-4 py-3 text-[13px] text-ink-soft">
          <UsersThree size={20} weight="duotone" className="mt-0.5 shrink-0 text-purple" />
          <p>
            In multi-participant tasks Neo applies the sensitivity policy: general
            task content shares freely; personal-sensitive info (compensation, SSN,
            medical, performance reviews, personal banking) is always blocked; grey
            areas DM the data owner for approval before sharing.{' '}
            <a href="#D8" className="font-medium text-blue hover:underline">
              See how that looks →
            </a>
          </p>
        </section>
      </div>
    </main>
  )
}

function RolePill({ role }: { role: Role }) {
  const styles: Record<Role, string> = {
    owner: 'bg-amber-soft text-ink',
    participant: 'bg-bubble text-ink-soft',
    observer: 'bg-line text-ink-muted',
  }
  const Icon = role === 'owner' ? CheckCircle : null
  return (
    <span
      className={clsx(
        'inline-flex items-center gap-1 rounded-pill px-2 py-0.5 text-2xs font-medium uppercase tracking-wide',
        styles[role],
      )}
    >
      {Icon && <Icon size={11} weight="fill" className="text-amber" />}
      {role}
    </span>
  )
}
