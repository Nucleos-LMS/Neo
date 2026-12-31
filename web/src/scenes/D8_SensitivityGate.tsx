import clsx from 'clsx'
import { CheckCircle, X as XIcon, ShieldWarning } from '@phosphor-icons/react'
import { PEOPLE, SELF, type Person } from '../lib/people'
import { TaskHeader } from '../components/TaskHeader'
import { NeoMessage, ParticipantMessage } from '../components/MessageBubble'
import { NeoAvatar, Avatar } from '../components/Avatar'
import { Composer } from '../components/Composer'

/**
 * Sensitivity DM-gate, OWNER side. This is the DM Neo sends to the data
 * owner asking permission to share something in a shared thread.
 */
export function D8_SensitivityGate() {
  return (
    <main className="min-h-dvh bg-canvas text-ink">
      <TaskHeader
        taskNumber={0}
        title="Neo · direct message"
        status="idle"
        source="vulcan"
      />

      <div className="mx-auto flex max-w-[44rem] flex-col gap-4 py-6 scene-reveal">
        <SectionLabel>
          From the Acme Q3 RFP review thread <span className="text-ink-muted">· 3 participants</span>
        </SectionLabel>

        <ParticipantMessage person={PEOPLE.morgan} time="10:16" source="vulcan">
          @echo what's the agreed support response time with Acme?
          Pulling for cross-reference.
        </ParticipantMessage>

        <NeoMessage time="10:17" source="vulcan">
          That's owned by Alex Chen — checking with them first.
        </NeoMessage>

        <div className="mx-4 my-2 border-t border-dashed border-line2 sm:mx-8" />

        <SectionLabel>
          Neo DM'd you <span className="text-ink-muted">· just now</span>
        </SectionLabel>

        <GateCard />

        <SectionLabel>You replied</SectionLabel>

        <div className="flex items-start justify-end gap-3 px-4 sm:px-8">
          <div className="flex max-w-[36rem] flex-col items-end">
            <div className="mb-1 text-2xs text-ink-muted">
              <span className="font-medium text-ink-soft">Alex Chen</span>{' '}
              <span aria-hidden="true">·</span> 10:18
            </div>
            <div className="rounded-card rounded-tr-sm bg-bubble px-4 py-2.5 text-ink border-l-[3px] border-l-red">
              <p className="text-[15px] leading-relaxed">
                Yes, Morgan's read in — they can see the cap.
              </p>
            </div>
          </div>
          <Avatar person={SELF} size="md" />
        </div>

        <NeoMessage time="10:18" source="vulcan">
          Posted in the thread. Logged the approval for audit.
        </NeoMessage>
      </div>

      <Composer placeholder="Talk to Neo…" />
    </main>
  )
}

function SectionLabel({ children }: { children: React.ReactNode }) {
  return (
    <div className="px-4 sm:px-8">
      <p className="text-2xs uppercase tracking-[0.15em] text-ink-muted">{children}</p>
    </div>
  )
}

function GateCard() {
  return (
    <div className="px-4 sm:px-8">
      <article
        aria-label="Sensitivity approval request"
        className={clsx(
          'flex gap-3 rounded-card border border-line bg-paper p-4 shadow-soft',
          'border-l-[3px] border-l-amber',
        )}
      >
        <NeoAvatar size="md" />
        <div className="flex-1 min-w-0">
          <div className="mb-1 flex items-center gap-2 text-2xs text-ink-muted">
            <span className="font-medium text-ink-soft">Neo</span>
            <span aria-hidden="true">·</span>
            <span className="tnum">10:17</span>
            <span aria-hidden="true">·</span>
            <span className="inline-flex items-center gap-1 rounded-pill bg-amber-soft px-1.5 py-0.5 font-medium uppercase tracking-wide text-amber">
              <ShieldWarning size={11} weight="duotone" />
              Approval needed
            </span>
          </div>
          <p className="text-[15px] leading-relaxed text-ink">
            <span className="font-medium">Morgan Lee</span> asked in the{' '}
            <span className="font-medium">Acme Q3 RFP review</span> thread:
          </p>
          <blockquote className="my-2 border-l-2 border-line2 pl-3 text-[14px] italic text-ink-soft">
            "What's the agreed support response time with Acme?"
          </blockquote>
          <p className="text-[14px] leading-relaxed text-ink-soft">
            It's owned by you. OK to share with the thread? Other participants who'd
            see your answer: <Avatars persons={[PEOPLE.riley, PEOPLE.jordan]} />.
          </p>

          <div className="mt-3 flex flex-wrap gap-2">
            <ApproveBtn />
            <DeclineBtn />
            <button
              type="button"
              className="ml-auto inline-flex items-center gap-1 rounded-pill border border-line2 bg-paper px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink-soft hover:border-ink/30 hover:bg-bubble focus:outline-none focus-visible:ring-2 focus-visible:ring-blue"
            >
              Reply with details
            </button>
          </div>

          <p className="mt-3 text-2xs text-ink-muted">
            Auto-expires in 23h 59m if you don't respond. Audit-logged either way.
          </p>
        </div>
      </article>
    </div>
  )
}

function Avatars({ persons }: { persons: Person[] }) {
  return (
    <span className="inline-flex -space-x-1 align-middle">
      {persons.map(p => (
        <Avatar key={p.id} person={p} size="xs" className="ring-2 ring-paper" />
      ))}
    </span>
  )
}

function ApproveBtn() {
  return (
    <button
      type="button"
      className={clsx(
        'inline-flex items-center gap-1.5 rounded-pill bg-green px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-on-green',
        'transition-colors duration-[var(--duration-base)] ease-humanist',
        'hover:brightness-110 focus:outline-none focus-visible:ring-2 focus-visible:ring-green focus-visible:ring-offset-2 focus-visible:ring-offset-paper',
      )}
    >
      <CheckCircle size={13} weight="fill" />
      Approve
    </button>
  )
}

function DeclineBtn() {
  return (
    <button
      type="button"
      className={clsx(
        'inline-flex items-center gap-1.5 rounded-pill border border-line2 bg-paper px-3 py-1.5 text-2xs font-medium uppercase tracking-wide text-ink-soft',
        'transition-colors duration-[var(--duration-base)] ease-humanist',
        'hover:border-red hover:bg-red-soft hover:text-red-deep focus:outline-none focus-visible:ring-2 focus-visible:ring-red',
      )}
    >
      <XIcon size={13} weight="bold" />
      Decline
    </button>
  )
}
