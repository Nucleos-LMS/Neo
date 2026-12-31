import { useState } from 'react'
import { PaperPlaneTilt, FloppyDisk, X as XIcon, Plus, Paperclip } from '@phosphor-icons/react'
import clsx from 'clsx'
import { AccentButton } from '../ui'
import { Avatar } from '../Avatar'
import type { Person } from '../../lib/people'
import { SELF } from '../../lib/people'

export type EmailDraft = {
  to: Person[]
  cc?: Person[]
  bcc?: Person[]
  subject: string
  body: string
}

export function EmailArtifact({ initial }: { initial: EmailDraft }) {
  const [draft, setDraft] = useState(initial)
  const [showCcBcc, setShowCcBcc] = useState((initial.cc?.length ?? 0) > 0 || (initial.bcc?.length ?? 0) > 0)
  return (
    <article
      aria-label="Email draft"
      className="ml-12 max-w-[40rem] overflow-hidden rounded-card border border-line bg-paper shadow-soft"
    >
      <header className="flex items-center justify-between border-b border-line px-4 py-2.5">
        <div className="flex items-center gap-2 text-2xs uppercase tracking-wide text-ink-muted">
          <span className="inline-block h-1.5 w-1.5 rounded-pill bg-sand" />
          Email draft
        </div>
        <button
          type="button"
          aria-label="Discard draft"
          className="rounded-pill p-1 text-ink-muted hover:bg-line/60 hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sage"
        >
          <XIcon size={14} weight="bold" />
        </button>
      </header>

      <div className="divide-y divide-line px-4 text-[14px]">
        <Row label="From">
          <span className="text-ink-soft">{SELF.name} &lt;{SELF.email}&gt;</span>
        </Row>
        <Row label="To">
          <RecipientChips
            value={draft.to}
            onRemove={p => setDraft(d => ({ ...d, to: d.to.filter(x => x.id !== p.id) }))}
          />
          {!showCcBcc && (
            <button
              type="button"
              onClick={() => setShowCcBcc(true)}
              className="ml-2 text-2xs font-medium text-blue underline-offset-2 hover:underline focus:outline-none focus-visible:underline"
            >
              Cc / Bcc
            </button>
          )}
        </Row>
        {showCcBcc && (
          <>
            <Row label="Cc">
              <RecipientChips
                value={draft.cc ?? []}
                onRemove={p => setDraft(d => ({ ...d, cc: (d.cc ?? []).filter(x => x.id !== p.id) }))}
              />
            </Row>
            <Row label="Bcc">
              <RecipientChips
                value={draft.bcc ?? []}
                onRemove={p => setDraft(d => ({ ...d, bcc: (d.bcc ?? []).filter(x => x.id !== p.id) }))}
              />
            </Row>
          </>
        )}
        <Row label="Subject">
          <input
            type="text"
            value={draft.subject}
            onChange={e => setDraft(d => ({ ...d, subject: e.target.value }))}
            spellCheck={false}
            className="w-full bg-transparent text-ink focus:outline-none"
          />
        </Row>
      </div>

      <div className="px-4 py-3">
        <label htmlFor="email-body" className="sr-only">Email body</label>
        <textarea
          id="email-body"
          value={draft.body}
          onChange={e => setDraft(d => ({ ...d, body: e.target.value }))}
          rows={Math.max(6, draft.body.split('\n').length + 1)}
          className={clsx(
            'w-full resize-y bg-transparent text-[15px] leading-[1.55] text-ink',
            'focus:outline-none font-serif',
          )}
        />
      </div>

      <footer className="flex items-center justify-between gap-2 border-t border-line bg-canvas/40 px-3 py-2">
        <div className="flex items-center gap-1 text-ink-muted">
          <IconBtn label="Attach file"><Paperclip size={15} weight="duotone" /></IconBtn>
          <IconBtn label="Add recipient"><Plus size={15} weight="bold" /></IconBtn>
        </div>
        <div className="flex items-center gap-2">
          <SecondaryBtn>
            <FloppyDisk size={14} weight="duotone" />
            Save draft
          </SecondaryBtn>
          <PrimaryBtn>
            <PaperPlaneTilt size={14} weight="fill" />
            Send
          </PrimaryBtn>
        </div>
      </footer>
    </article>
  )
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-baseline gap-3 py-2">
      <span className="w-14 shrink-0 text-2xs uppercase tracking-wide text-ink-muted">
        {label}
      </span>
      <div className="flex-1 min-w-0 flex flex-wrap items-center gap-1.5">
        {children}
      </div>
    </div>
  )
}

function RecipientChips({
  value,
  onRemove,
}: {
  value: Person[]
  onRemove: (p: Person) => void
}) {
  if (value.length === 0) {
    return <span className="text-ink-muted">…</span>
  }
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
            className="-mr-0.5 rounded-pill p-0.5 text-ink-muted hover:bg-paper/50 hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sage-deep"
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

function IconBtn({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <button
      type="button"
      aria-label={label}
      className="rounded-pill p-1.5 hover:bg-bubble focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
    >
      {children}
    </button>
  )
}
