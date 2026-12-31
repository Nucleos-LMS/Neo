import { Link, CaretRight, Sparkle, EnvelopeOpen, CalendarBlank, ChatCircleDots, Lightning } from '@phosphor-icons/react'
import clsx from 'clsx'
import { PEOPLE, SELF, type Person } from '../lib/people'
import { Avatar, NeoAvatar } from '../components/Avatar'
import { StatusCycler } from '../components/StatusCycler'
import { NeoIcon } from '../components/NeoIcon'

export function D1_Home() {
  return (
    <main className="min-h-dvh bg-canvas text-ink">
      {/* Top brand bar */}
      <header
        className="edge-solid sticky top-0 z-10 border-b border-line bg-canvas/85 backdrop-blur"
        style={{
          backgroundImage:
            'var(--color-stripe), linear-gradient(to bottom, var(--color-canvas), var(--color-canvas))',
          backgroundRepeat: 'no-repeat, no-repeat',
          backgroundSize: '100% 2px, 100% 100%',
          backgroundPosition: 'top, top',
        }}
      >
        <div className="mx-auto flex max-w-[64rem] items-center gap-3 px-4 py-3 sm:px-8">
          <NeoIcon size={28} />
          <h1 className="text-[18px] font-medium tracking-tight text-ink">Neo</h1>
          <nav className="ml-2 flex items-center gap-1 text-2xs uppercase tracking-wide text-ink-muted">
            <NavLink active>Home</NavLink>
            <NavLink href="#D10">Tasks</NavLink>
            <NavLink>Files</NavLink>
            <NavLink>Skills</NavLink>
            <NavLink>Connections</NavLink>
          </nav>
          <div className="ml-auto flex items-center gap-2">
            <Avatar person={SELF} size="sm" />
          </div>
        </div>
      </header>

      <div className="mx-auto max-w-[64rem] px-4 pt-10 sm:px-8 scene-reveal">
        {/* Hero greeting */}
        <section>
          <p className="text-2xs uppercase tracking-[0.18em] text-ink-muted">Thursday · June 4</p>
          <h2 className="mt-2 text-[44px] leading-[1.05] font-medium text-ink">
            Morning, Alex. <span className="font-serif italic text-oxblood">Three things</span>
            <br /> wanting your eyes today.
          </h2>
        </section>

        {/* What Neo is working on right now */}
        <section className="mt-10">
          <div className="mb-3 flex items-baseline justify-between">
            <h3 className="text-2xs uppercase tracking-[0.18em] text-ink-muted">Right now</h3>
            <a href="#D10" className="text-2xs font-medium text-blue hover:underline">
              all tasks →
            </a>
          </div>
          <div className="overflow-hidden rounded-card border border-line bg-paper">
            <ActivityRow
              icon={<StatusCycler status="pending" size={16} />}
              label="Drafting reply to Morgan Lee · Acme reseller redlines"
              meta="task #1145 · 2 min in"
            />
            <ActivityRow
              icon={<StatusCycler status="pending" size={16} />}
              label="Diffing Q3 RFP v3 → v4 for the shared review thread"
              meta="task #1162 · 12 sec in"
            />
            <ActivityRow
              icon={<StatusCycler status="done" size={16} />}
              label="Inbox triage · 3 actionable, 7 FYI, 8 archived"
              meta="task #1129 · completed 14 min ago"
            />
          </div>
        </section>

        {/* Action stack — drafts awaiting send */}
        <section className="mt-10 grid gap-4 sm:grid-cols-2">
          <StatTile
            icon={<EnvelopeOpen size={20} weight="duotone" className="text-blue" />}
            label="Drafts awaiting your send"
            count={2}
            preview="To Morgan Lee · Reseller agreement · 2 hrs ago"
            href="#D2"
          />
          <StatTile
            icon={<CalendarBlank size={20} weight="duotone" className="text-blue" />}
            label="Invites awaiting your send"
            count={1}
            preview="Acme ↔ Product11 · Q2 sync · Tue 2pm PT"
            href="#D4"
          />
          <StatTile
            icon={<ChatCircleDots size={20} weight="duotone" className="text-purple" />}
            label="Shared threads with new activity"
            count={3}
            preview="Acme Q3 RFP review · Morgan, Riley, Jordan"
            href="#D7"
          />
          <StatTile
            icon={<Sparkle size={20} weight="duotone" className="text-amber" />}
            label="Neo nudges"
            count={2}
            preview="Casey Morgan's standing review prep is due tomorrow"
          />
        </section>

        {/* Today's surface */}
        <section className="mt-10">
          <h3 className="mb-3 text-2xs uppercase tracking-[0.18em] text-ink-muted">Today</h3>
          <div className="grid gap-3 sm:grid-cols-3">
            <MeetingCard
              when="10:30"
              title="Acme · weekly check-in"
              with_={[PEOPLE.morgan, PEOPLE.riley]}
              tone="now"
            />
            <MeetingCard
              when="13:00"
              title="Quarterly with Riley"
              with_={[PEOPLE.riley]}
              tone="upcoming"
            />
            <MeetingCard
              when="15:30"
              title="Casey ↔ Alex 1:1"
              with_={[PEOPLE.casey]}
              tone="upcoming"
            />
          </div>
        </section>

        {/* Footer hint */}
        <section className="mt-12 mb-16 flex items-center gap-3 rounded-card border border-dashed border-line2 bg-paper/60 px-4 py-3">
          <NeoAvatar size="sm" />
          <p className="text-[14px] leading-relaxed text-ink-soft">
            Talk to me anywhere — DM, the call line, or right here.{' '}
            <a href="#D2" className="font-medium text-blue hover:underline">
              Start a new task →
            </a>
          </p>
        </section>
      </div>
    </main>
  )
}

function NavLink({
  children,
  active,
  href,
}: {
  children: React.ReactNode
  active?: boolean
  href?: string
}) {
  return (
    <a
      href={href ?? '#'}
      className={clsx(
        'rounded-pill px-2.5 py-1 transition-colors',
        active
          ? 'bg-ink text-canvas'
          : 'text-ink-muted hover:bg-bubble hover:text-ink',
      )}
    >
      {children}
    </a>
  )
}

function ActivityRow({
  icon,
  label,
  meta,
}: {
  icon: React.ReactNode
  label: string
  meta: string
}) {
  return (
    <div className="flex items-center gap-3 border-b border-line px-4 py-3 last:border-b-0">
      <div className="shrink-0">{icon}</div>
      <p className="flex-1 truncate text-[14px] text-ink">{label}</p>
      <span className="hidden text-2xs text-ink-muted sm:inline tnum">{meta}</span>
    </div>
  )
}

function StatTile({
  icon,
  label,
  count,
  preview,
  href,
}: {
  icon: React.ReactNode
  label: string
  count: number
  preview: string
  href?: string
}) {
  const Tag = href ? 'a' : 'div'
  return (
    <Tag
      href={href}
      className={clsx(
        'group block rounded-card border border-line bg-paper p-4 shadow-soft',
        'transition-[border-color,box-shadow] duration-[var(--duration-base)] ease-humanist',
        href && 'hover:border-ink/30 hover:shadow-lift',
      )}
    >
      <div className="flex items-start gap-3">
        <span className="inline-flex h-9 w-9 items-center justify-center rounded-pill bg-bubble">
          {icon}
        </span>
        <div className="flex-1 min-w-0">
          <p className="text-2xs uppercase tracking-wide text-ink-muted">{label}</p>
          <p className="mt-0.5 flex items-baseline gap-2 text-[28px] font-medium leading-none text-ink tnum">
            {count}
            {href && (
              <CaretRight
                size={16}
                weight="bold"
                className="text-ink-muted opacity-0 transition-opacity group-hover:opacity-100"
              />
            )}
          </p>
        </div>
      </div>
      <p className="mt-3 truncate text-[13px] text-ink-soft">{preview}</p>
    </Tag>
  )
}

function MeetingCard({
  when,
  title,
  with_,
  tone,
}: {
  when: string
  title: string
  with_: Person[]
  tone: 'now' | 'upcoming'
}) {
  return (
    <div
      className={clsx(
        'rounded-card border bg-paper p-4',
        tone === 'now' ? 'border-molten' : 'border-line',
      )}
    >
      <div className="flex items-center gap-2 text-2xs uppercase tracking-wide tnum">
        <span
          className={clsx(
            'inline-flex items-center gap-1 rounded-pill px-1.5 py-0.5',
            tone === 'now' ? 'bg-molten text-on-molten' : 'bg-blue-soft text-blue-deep',
          )}
        >
          {tone === 'now' && <Lightning size={10} weight="fill" />}
          <span className="font-medium normal-case tracking-normal">{tone === 'now' ? 'live' : 'upcoming'}</span>
        </span>
        <span className="text-ink-muted">·</span>
        <span className="text-ink-soft">{when}</span>
      </div>
      <p className="mt-2 text-[15px] font-medium text-ink">{title}</p>
      <div className="mt-2 flex -space-x-1.5">
        {with_.map(p => (
          <Avatar key={p.id} person={p} size="xs" className="ring-2 ring-paper" />
        ))}
      </div>
    </div>
  )
}

// Make TS happy about the `Link` import being unused — strip it.
void Link
