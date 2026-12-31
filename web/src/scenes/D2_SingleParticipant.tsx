import { useState } from 'react'
import { PEOPLE, SELF, type Person } from '../lib/people'
import { TaskHeader } from '../components/TaskHeader'
import { UserMessage, NeoMessage } from '../components/MessageBubble'
import { ToolCall, ToolCallGroup } from '../components/ToolCall'
import { PersonPill, DatePill, ChannelPill } from '../components/Pill'
import { EmailArtifact } from '../components/artifacts/EmailArtifact'
import { Composer } from '../components/Composer'

export function D2_SingleParticipant() {
  const [recipient, setRecipient] = useState<Person>(PEOPLE.morgan)
  const [date, setDate] = useState('Feb 15 – Feb 17')
  const [channel, setChannel] = useState<{ id: 'slack' | 'email' | 'teams'; label: string }>({
    id: 'email',
    label: 'Email',
  })
  return (
    <main className="min-h-dvh bg-canvas text-ink">
      <TaskHeader
        taskNumber={1145}
        title="Acme reseller agreement — next steps"
        status="pending"
        source="vulcan"
      />

      <div className="mx-auto flex max-w-[50rem] flex-col gap-6 py-6 scene-reveal">
        <UserMessage person={SELF} time="11:14" source="vulcan">
          Draft a follow-up to{' '}
          <span className="font-medium">Morgan</span> about the reseller agreement — next steps on
          the redlines they sent Friday. Schedule a follow-up call too.
        </UserMessage>

        <NeoMessage time="11:14" source="vulcan">
          Got it. I'll pull up the redlines, draft a reply to{' '}
          <PersonPill
            value={recipient}
            options={[PEOPLE.morgan, PEOPLE.jordan, PEOPLE.riley, PEOPLE.sam]}
            onChange={setRecipient}
          />{' '}
          via{' '}
          <ChannelPill
            value={channel}
            options={[
              { id: 'email', label: 'Email' },
              { id: 'slack', label: 'Slack' },
              { id: 'teams', label: 'Teams' },
            ]}
            onChange={setChannel}
          />
          , and find a slot in your calendar{' '}
          <DatePill
            value={date}
            options={['Feb 15 – Feb 17', 'Feb 18 – Feb 20', 'Feb 22 – Feb 24']}
            onChange={setDate}
          />{' '}
          to propose for the follow-up.
        </NeoMessage>

        <ToolCallGroup>
          <ToolCall
            name="drive_search_files"
            summary='Found 3 files matching "Acme reseller redlines"'
            detail={`Query: "Acme reseller redlines"\n→ Acme — Sample Agreement v3 (redlined by Morgan) · modified Fri 4:21pm\n→ Acme — Sample Agreement v2 · modified Wed\n→ Acme — Sample summary · modified 3 weeks ago`}
          />
          <ToolCall
            name="gmail_search_messages"
            summary="Last 4 threads with Morgan Lee (Acme)"
          />
          <ToolCall
            name="gcal_find_meeting_times"
            summary="3 conflict-free 30-min slots between Feb 15 – 17"
            detail={`Slots (your tz, America/Los_Angeles):\n• Mon Feb 15, 10:30–11:00\n• Tue Feb 16, 14:00–14:30\n• Wed Feb 17,  9:30–10:00`}
          />
        </ToolCallGroup>

        <NeoMessage time="11:17" source="vulcan">
          Here's the draft — Morgan's redlines centered on the support response time and the notice
          period. I've addressed both inline and proposed three call times for next week. Look it
          over and send when ready.
        </NeoMessage>

        <EmailArtifact
          initial={{
            to: [PEOPLE.morgan],
            cc: [PEOPLE.jordan],
            subject: 'Sample Agreement — responses to your redlines & a quick call',
            body: `Hi Morgan,

Thanks for the redlines on v3 — quick responses to the two that need discussion, plus a few smaller edits accepted directly:

1. Support response time. One business day works for us, and it matches what we already do with Riley's team.

2. Notice period. The wording you proposed works on our side.

I've accepted the smaller edits directly. Marked-up copy attached.

For next steps, I'd like to walk through these on a quick call. Any of these work?
 • Mon Feb 15, 10:30–11:00 PT
 • Tue Feb 16, 14:00–14:30 PT
 • Wed Feb 17,  9:30–10:00 PT

Best,
Alex`,
          }}
        />
      </div>

      <Composer placeholder="Reply, refine, or ask Neo something else…" />
    </main>
  )
}
