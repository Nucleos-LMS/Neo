// Landing-page screenshot stub. The landing at / is
// PUBLIC, so every name, address and company here is FICTIONAL (example.com,
// made-up people). Everything not overridden falls through to apiStub.
export * from './apiStub'

const now = Math.floor(Date.now() / 1000)
const ME = 'jordan@example.com'

export async function getMe() { return { email: ME, name: 'Jordan', accounts: [] } }
export async function getParticipants(_t: number | string, _s?: AbortSignal) {
  return { owner: ME, participants: [{ email: 'priya@example.com' }, { email: 'sam@example.com' }] }
}

const SCENE = [
  { id: 1, kind: 'message' as const, is_owner: true, created_at: now - 600,
    body: 'Find 30 minutes with Maya at Harbor & Pine next week, draft the invite, and pull the signed order form before the call.' },
  { id: 2, kind: 'message' as const, created_at: now - 540,
    body: 'Both calendars are clear **Tue 10:00 to 10:30 AM**. I found the signed order form in your Drive (signed Nov 18) and attached it. The reply and the hold are ready for your OK.' },
  { id: 3, kind: 'draft' as const, created_at: now - 530, draft_id: 'email-harbor-pine',
    draft_meta: { type: 'email', to: ['maya@harborandpine.example.com'], subject: 'Quick sync next week',
      body: 'Hi Maya,\n\nDoes Tuesday at 10:00 AM work for a quick 30 minute call? I attached the signed order form so we can walk through the rollout dates.\n\nThanks,\nJordan' } },
  { id: 4, kind: 'draft' as const, created_at: now - 520, draft_id: 'cal-harbor-pine',
    draft_meta: { type: 'calendar', title: 'Harbor & Pine sync', date: 'Tue', time: '10:00 AM',
      attendees: ['maya@harborandpine.example.com'] } },
]

export async function getTask(taskNumber: number | string, _s?: AbortSignal, _t?: number) {
  return {
    task: { task_number: Number(taskNumber), title: 'Harbor & Pine kickoff', status: 'pending' as const,
      cost_usd: 0.12, cost_turns: 1, starred: false,
      tools: [{ key: 'outlook', label: 'Outlook', icon_url: null },
              { key: 'calendar', label: 'Calendar', icon_url: null },
              { key: 'drive', label: 'Drive', icon_url: null }] },
    messages: SCENE, last_id: SCENE.length, is_live: false,
  }
}
