import { PEOPLE, SELF } from '../lib/people'
import { TaskHeader } from '../components/TaskHeader'
import { UserMessage, NeoMessage } from '../components/MessageBubble'
import { ToolCall, ToolCallGroup } from '../components/ToolCall'
import { CalendarArtifact } from '../components/artifacts/CalendarArtifact'
import { Composer } from '../components/Composer'

export function D4_CalendarArtifact() {
  return (
    <main className="min-h-dvh bg-canvas text-ink">
      <TaskHeader
        taskNumber={1147}
        title="Quarterly sync with Riley"
        status="pending"
        source="vulcan"
      />

      <div className="mx-auto flex max-w-[50rem] flex-col gap-6 py-6 scene-reveal">
        <UserMessage person={SELF} time="9:02" source="vulcan">
          Set up our quarterly with Riley for next week, 30 min, video. They're flexible
          Tuesday or Wednesday afternoon their time.
        </UserMessage>

        <NeoMessage time="9:02" source="vulcan">
          Pulled Riley's calendar across the window. Tuesday 2:00 PT is the best mutual
          slot — gives Riley afternoon focus time and clears your morning. Draft below;
          tap any field to refine.
        </NeoMessage>

        <ToolCallGroup>
          <ToolCall name="gcal_find_meeting_times" summary="Found 2 conflict-free slots Tue/Wed" />
          <ToolCall name="gcal_list_events" summary="Checked Riley's tentative blocks" />
        </ToolCallGroup>

        <CalendarArtifact
          initial={{
            title: 'Acme ↔ Product11 · Q2 sync',
            attendees: [PEOPLE.riley, SELF],
            date: 'Tue, Jun 9',
            time: '2:00 – 2:30 PM PT',
            location: undefined,
            description: `Quick alignment on Q2 priorities, blockers, and the integration timeline.

Loose agenda:
 • Q2 wins recap
 • Open blockers
 • Integration scope check
 • What you need from us before Q3`,
          }}
        />

        <NeoMessage time="9:03" source="vulcan">
          I'll send it as soon as you tap Send invite. If you'd rather propose three times
          instead of locking one in, say the word and I'll switch to a poll.
        </NeoMessage>
      </div>

      <Composer placeholder="Reply, refine, or ask Neo something else…" />
    </main>
  )
}
