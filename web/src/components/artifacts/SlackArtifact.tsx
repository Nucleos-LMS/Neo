import { useState } from 'react'
import {
  PaperPlaneTilt,
  X as XIcon,
  Hash,
  At,
  Clock,
  Smiley,
  Paperclip,
} from '@phosphor-icons/react'
import clsx from 'clsx'
import { AccentButton } from '../ui'
import { Avatar } from '../Avatar'
import type { Person } from '../../lib/people'

export type SlackDraft =
  | { kind: 'channel'; channel: string; body: string; scheduleAt?: string }
  | { kind: 'dm'; to: Person; body: string; scheduleAt?: string }

export function SlackArtifact({ initial }: { initial: SlackDraft }) {
  const [draft, setDraft] = useState(initial)
  return (
    <article
      aria-label="Slack message draft"
      className="ml-12 max-w-[40rem] overflow-hidden rounded-card border border-line bg-paper shadow-soft"
    >
      <header className="flex items-center justify-between border-b border-line px-4 py-2.5">
        <div className="flex items-center gap-2 text-2xs uppercase tracking-wide text-ink-muted">
          <span className="font-mono text-[14px] text-purple">#</span>
          Slack message
        </div>
        <button
          type="button"
          aria-label="Discard message"
          className="rounded-pill p-1 text-ink-muted hover:bg-line/60 hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-purple"
        >
          <XIcon size={14} weight="bold" />
        </button>
      </header>

      <div className="flex items-center gap-2 border-b border-line px-4 py-2 text-[14px]">
        <span className="text-2xs uppercase tracking-wide text-ink-muted">To</span>
        {draft.kind === 'channel' ? (
          <span className="inline-flex items-center gap-1 rounded-pill bg-purple-soft px-2 py-0.5 text-purple-deep">
            <Hash size={12} weight="bold" />
            <span className="font-medium">{draft.channel}</span>
          </span>
        ) : (
          <span className="inline-flex items-center gap-1.5 rounded-pill bg-bubble px-2 py-0.5">
            <At size={11} weight="bold" className="text-ink-muted" />
            <Avatar person={draft.to} size="xs" />
            <span className="font-medium text-ink">{draft.to.name}</span>
          </span>
        )}
      </div>

      <div className="px-4 py-3">
        <label htmlFor="slack-body" className="sr-only">Slack message body</label>
        <textarea
          id="slack-body"
          value={draft.body}
          onChange={e => setDraft(d => ({ ...d, body: e.target.value }))}
          rows={Math.max(4, draft.body.split('\n').length)}
          className="w-full resize-y bg-transparent text-[15px] leading-[1.55] text-ink focus:outline-none"
        />
      </div>

      <footer className="flex items-center justify-between gap-2 border-t border-line bg-canvas/40 px-3 py-2">
        <div className="flex items-center gap-1 text-ink-muted">
          <IconBtn label="Attach"><Paperclip size={15} weight="duotone" /></IconBtn>
          <IconBtn label="Mention someone"><At size={15} weight="bold" /></IconBtn>
          <IconBtn label="Emoji"><Smiley size={15} weight="duotone" /></IconBtn>
          <span className="ml-1 text-2xs text-ink-muted">
            {draft.scheduleAt ? `Scheduled · ${draft.scheduleAt}` : 'Sends immediately'}
          </span>
        </div>
        <div className="flex items-center gap-2">
          <SecondaryBtn>
            <Clock size={13} weight="duotone" />
            Schedule
          </SecondaryBtn>
          <PrimaryBtn>
            <PaperPlaneTilt size={13} weight="fill" />
            Send
          </PrimaryBtn>
        </div>
      </footer>
    </article>
  )
}

function PrimaryBtn({ children }: { children: React.ReactNode }) {
  return (
    <AccentButton
      accent="purple"
      weight="medium"
      uppercase
      hover="none"
      className={clsx(
        'transition-colors duration-[var(--duration-base)] ease-humanist',
        'hover:brightness-110 focus:outline-none focus-visible:ring-2 focus-visible:ring-purple focus-visible:ring-offset-2 focus-visible:ring-offset-paper',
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
        'hover:border-ink/30 hover:bg-bubble focus:outline-none focus-visible:ring-2 focus-visible:ring-purple',
      )}
    >
      {children}
    </button>
  )
}

function IconBtn({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <button
      type="button"
      aria-label={label}
      className="rounded-pill p-1.5 hover:bg-bubble focus:outline-none focus-visible:ring-2 focus-visible:ring-purple"
    >
      {children}
    </button>
  )
}
