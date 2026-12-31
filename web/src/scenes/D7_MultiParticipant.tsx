import { useState } from 'react'
import { PEOPLE, SELF, type Person } from '../lib/people'
import { TaskHeader } from '../components/TaskHeader'
import {
  UserMessage,
  NeoMessage,
  ParticipantMessage,
} from '../components/MessageBubble'
import { PersonPill, FilePill } from '../components/Pill'
import { ToolCall, ToolCallGroup } from '../components/ToolCall'
import { Composer } from '../components/Composer'

export function D7_MultiParticipant() {
  const [owner, setOwner] = useState<Person>(SELF)
  const [rfp, setRfp] = useState('Acme · Q3 RFP draft v4')
  return (
    <main className="min-h-dvh bg-canvas text-ink">
      <TaskHeader
        taskNumber={1162}
        title="Acme Q3 RFP — collaborative review"
        status="pending"
        source="vulcan"
        participants={[SELF, PEOPLE.morgan, PEOPLE.riley, PEOPLE.jordan]}
      />

      <div className="mx-auto flex max-w-[50rem] flex-col gap-6 py-6 scene-reveal">
        <ParticipantMessage person={PEOPLE.morgan} time="10:11" source="vulcan">
          Started a shared task for the Q3 RFP — Riley and Jordan, joining you in.
          Neo has access to the draft.
        </ParticipantMessage>

        <ParticipantMessage person={PEOPLE.riley} time="10:12" source="vulcan">
          @echo what's the latest on the technical-fit section? Did anything change
          since v3?
        </ParticipantMessage>

        <NeoMessage time="10:12" source="vulcan">
          Comparing v3 → v4 of{' '}
          <FilePill
            value={rfp}
            options={['Acme · Q3 RFP draft v4', 'Acme · Q3 RFP draft v3', 'Acme · Q3 RFP draft v2']}
            onChange={setRfp}
          />
          . The technical-fit section was rewritten — three substantive changes: SLA
          target moved from 99.5 → 99.9, on-prem deployment added as an option,
          benchmarks updated against the latest run.
        </NeoMessage>

        <ToolCallGroup>
          <ToolCall name="drive_read_file_content" summary="Read v3 + v4, diffed §technical-fit" />
        </ToolCallGroup>

        <ParticipantMessage person={PEOPLE.jordan} time="10:14" source="vulcan">
          @echo what did our last call with Riley's team say about on-prem?
          Remember anything from the meeting notes?
        </ParticipantMessage>

        <NeoMessage time="10:15" source="vulcan">
          From the May 28 sync (transcript): Riley's team confirmed on-prem is
          a hard requirement for their larger customers but not for smaller
          customers. That matches the dual-option language in v4.
        </NeoMessage>

        <ParticipantMessage person={PEOPLE.morgan} time="10:16" source="vulcan">
          @echo what's the agreed support response time with Acme?
          Pulling for cross-reference.
        </ParticipantMessage>

        <NeoMessage time="10:17" source="vulcan">
          Checking with{' '}
          <PersonPill
            value={owner}
            options={[SELF, PEOPLE.casey, PEOPLE.sam]}
            onChange={setOwner}
          />{' '}
          before answering that — the support agreement is in their scope.
          I'll post here when they respond.
        </NeoMessage>

        <UserMessage person={SELF} time="10:18" source="vulcan">
          Approved — Morgan can see the response time.
        </UserMessage>

        <NeoMessage time="10:18" source="vulcan">
          The agreed support response time is one business day. Approved by Alex
          Example.
        </NeoMessage>
      </div>

      <Composer placeholder="Add to the thread, or @echo a question…" />
    </main>
  )
}
