import { useState } from 'react'
import {
  PaperPlaneTilt,
  X as XIcon,
  Plus,
  Calendar,
  Clock,
  MapPin,
  VideoCamera,
} from '@phosphor-icons/react'
import clsx from 'clsx'
import { AccentButton } from '../ui'
import { Avatar } from '../Avatar'
import type { Person } from '../../lib/people'

export type CalendarDraft = {
  title: string
  attendees: Person[]
  date: string
  time: string
  location?: string
  conferenceUrl?: string
  description: string
}

export function CalendarArtifact({ initial }: { initial: CalendarDraft }) {
  const [draft, setDraft] = useState(initial)
  return (
    <article
      aria-label="Calendar invite draft"
      className="ml-12 max-w-[40rem] overflow-hidden rounded-card border border-line bg-paper shadow-soft"
    >
      <header className="flex items-center justify-between border-b border-line px-4 py-2.5">
        <div className="flex items-center gap-2 text-2xs uppercase tracking-wide text-ink-muted">
          <Calendar size={14} weight="duotone" className="text-blue" />
          Calendar invite
        </div>
        <button
          type="button"
          aria-label="Discard invite"
          className="rounded-pill p-1 text-ink-muted hover:bg-line/60 hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
        >
          <XIcon size={14} weight="bold" />
        </button>
      </header>

      <div className="px-4 py-3">
        <label htmlFor="cal-title" className="sr-only">Title</label>
        <input
          id="cal-title"
          type="text"
          value={draft.title}
          onChange={e => setDraft(d => ({ ...d, title: e.target.value }))}
          spellCheck={false}
          className="w-full bg-transparent text-[18px] font-medium leading-snug text-ink focus:outline-none"
        />
      </div>

      <div className="divide-y divide-line px-4 text-[14px]">
        <Row icon={<Clock size={14} weight="duotone" className="text-blue" />}>
          <span className="font-medium text-ink tnum">{draft.date}</span>
          <span className="text-ink-muted">·</span>
          <span className="text-ink-soft tnum">{draft.time}</span>
          <button
            type="button"
            className="ml-auto text-2xs font-medium text-blue underline-offset-2 hover:underline"
          >
            change
          </button>
        </Row>
        <Row icon={<AttendeeIcon />}>
          <AttendeeChips
            value={draft.attendees}
            onRemove={p =>
              setDraft(d => ({ ...d, attendees: d.attendees.filter(x => x.id !== p.id) }))
            }
          />
          <button
            type="button"
            aria-label="Add attendee"
            className="ml-1 inline-flex items-center gap-1 rounded-pill border border-dashed border-line2 px-2 py-0.5 text-2xs font-medium text-ink-muted hover:border-blue hover:text-blue"
          >
            <Plus size={11} weight="bold" />
            add
          </button>
        </Row>
        <Row icon={<MapPin size={14} weight="duotone" className="text-orange" />}>
          <input
            type="text"
            value={draft.location ?? ''}
            placeholder="Add location"
            onChange={e => setDraft(d => ({ ...d, location: e.target.value }))}
            className="w-full bg-transparent text-ink placeholder:text-ink-muted focus:outline-none"
          />
        </Row>
        <Row icon={<VideoCamera size={14} weight="duotone" className="text-purple" />}>
          <span className="text-blue font-medium">{draft.conferenceUrl ?? 'meet.google.com/auto-generated'}</span>
        </Row>
      </div>

      <div className="px-4 py-3">
        <label htmlFor="cal-desc" className="sr-only">Description</label>
        <textarea
          id="cal-desc"
          value={draft.description}
          onChange={e => setDraft(d => ({ ...d, description: e.target.value }))}
          rows={Math.max(3, draft.description.split('\n').length + 1)}
          className="w-full resize-y bg-transparent text-[14px] leading-[1.55] text-ink-soft focus:outline-none"
        />
      </div>

      <footer className="flex items-center justify-end gap-2 border-t border-line bg-canvas/40 px-3 py-2">
        <SecondaryBtn>Save draft</SecondaryBtn>
        <PrimaryBtn>
          <PaperPlaneTilt size={14} weight="fill" />
          Send invite
        </PrimaryBtn>
      </footer>
    </article>
  )
}

function Row({ icon, children }: { icon: React.ReactNode; children: React.ReactNode }) {
  return (
    <div className="flex items-center gap-3 py-2">
      <span className="inline-flex h-6 w-6 shrink-0 items-center justify-center">{icon}</span>
      <div className="flex-1 min-w-0 flex flex-wrap items-center gap-1.5">{children}</div>
    </div>
  )
}

function AttendeeIcon() {
  return (
    <svg
      width={14}
      height={14}
      viewBox="0 0 24 24"
      fill="none"
      className="text-green"
      aria-hidden="true"
    >
      <circle cx="9" cy="8" r="3.5" fill="currentColor" opacity="0.4" />
      <circle cx="16" cy="9" r="2.8" fill="currentColor" opacity="0.7" />
      <path
        d="M 3 19 q 0 -4 6 -4 t 6 4 z"
        fill="currentColor"
        opacity="0.4"
      />
      <path
        d="M 13 19 q 0 -3 4 -3 t 4 3 z"
        fill="currentColor"
        opacity="0.7"
      />
    </svg>
  )
}

function AttendeeChips({
  value,
  onRemove,
}: {
  value: Person[]
  onRemove: (p: Person) => void
}) {
  return (
    <>
      {value.map(p => (
        <span
          key={p.id}
          className="inline-flex items-center gap-1.5 rounded-pill bg-bubble px-2 py-0.5 text-2xs font-medium text-ink"
        >
          <Avatar person={p} size="xs" />
          <span>{p.name}</span>
          <button
            type="button"
            aria-label={`Remove ${p.name}`}
            onClick={() => onRemove(p)}
            className="-mr-0.5 rounded-pill p-0.5 text-ink-muted hover:bg-paper/50 hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
          >
            <XIcon size={10} weight="bold" />
          </button>
        </span>
      ))}
    </>
  )
}

function PrimaryBtn({ children }: { children: React.ReactNode }) {
  return (
    <AccentButton
      weight="medium"
      uppercase
      hover="none"
      className={clsx(
        'transition-colors duration-[var(--duration-base)] ease-humanist',
        'hover:brightness-110 focus:outline-none focus-visible:ring-2 focus-visible:ring-blue focus-visible:ring-offset-2 focus-visible:ring-offset-paper',
      )}
    >
      {children}
    </AccentButton>
  )
}

function SecondaryBtn({ children }: { children: React.ReactNode }) {
  return (
    <button
      type="button"
      className={clsx(
        'inline-flex items-center gap-1.5 rounded-pill border border-line2 bg-paper px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink-soft',
        'transition-colors duration-[var(--duration-base)] ease-humanist',
        'hover:border-ink/30 hover:bg-bubble focus:outline-none focus-visible:ring-2 focus-visible:ring-blue',
      )}
    >
      {children}
    </button>
  )
}
