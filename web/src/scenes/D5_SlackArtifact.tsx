import { PEOPLE, SELF } from '../lib/people'
import { TaskHeader } from '../components/TaskHeader'
import { UserMessage, NeoMessage } from '../components/MessageBubble'
import { ToolCall, ToolCallGroup } from '../components/ToolCall'
import { SlackArtifact } from '../components/artifacts/SlackArtifact'
import { Composer } from '../components/Composer'

export function D5_SlackArtifact() {
  return (
    <main className="min-h-dvh bg-canvas text-ink">
      <TaskHeader
        taskNumber={1149}
        title="Heads-up to #acme-ops"
        status="pending"
        source="vulcan"
      />

      <div className="mx-auto flex max-w-[50rem] flex-col gap-6 py-6 scene-reveal">
        <UserMessage person={SELF} time="14:21" source="vulcan">
          Drop a short heads-up in #acme-ops that the integration test cluster is going
          down for maintenance tonight 10pm–midnight PT.
        </UserMessage>

        <NeoMessage time="14:21" source="vulcan">
          Drafted. Edit the channel or wording inline, then send.
        </NeoMessage>

        <ToolCallGroup>
          <ToolCall name="slack_search_channels" summary="Found #acme-ops · 24 members" />
        </ToolCallGroup>

        <SlackArtifact
          initial={{
            kind: 'channel',
            channel: 'acme-ops',
            body: `Heads-up: integration test cluster going down for maintenance **tonight 10pm–midnight PT**. Anything in-flight will requeue automatically. Page me if it isn't back by 12:30am.`,
          }}
        />

        <NeoMessage time="14:22" source="vulcan">
          Want me to also DM Morgan Lee — they had a long-running job earlier today that
          might be affected.
        </NeoMessage>
        <SlackArtifact
          initial={{
            kind: 'dm',
            to: PEOPLE.morgan,
            body: `Hey — flagging that the integration test cluster is dropping for maintenance 10pm–midnight PT. Your batch from earlier should be safe but checking. Anything I should keep running till then?`,
          }}
        />
      </div>

      <Composer placeholder="Reply, refine, or ask Neo something else…" />
    </main>
  )
}
