import { expect, it, vi, afterEach } from 'vitest'
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react'

import { EditableChatDraftCard } from './EditableChatDraftCard'

// Regression: a Slack DM card's "To" read
// "#U0EXAMPLEAA". The server already resolves the target (draft_meta._target,
// slack_target.label_for) but the fix only taught the READ-ONLY
// Slack card to use it; every draft with a draft_id renders this editable one.

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function stubFetch() {
  const f = vi.fn(async () => new Response(JSON.stringify({ channels: [] }), { status: 200 }))
  vi.stubGlobal('fetch', f)
  return f
}

const base = { type: 'slack', body: 'Hi Finley', draft_id: 'slack-x' }

it('shows the server-resolved person, not a #-prefixed user id', () => {
  stubFetch()
  render(
    <EditableChatDraftCard
      taskNumber={3606}
      draftId="slack-x"
      kind="slack"
      meta={{ ...base, channel: 'U0EXAMPLEAA',
        _target: { label: 'Finley Example', kind: 'user', raw: 'U0EXAMPLEAA' } } as never}
      onSend={async () => {}}
    />,
  )
  expect(screen.getByText('Finley Example')).toBeTruthy()
  expect(screen.queryByText(/#U0EXAMPLEAA/)).toBeNull()
})

it('never prefixes a bare user id with # when the server could not name it', () => {
  stubFetch()
  render(
    <EditableChatDraftCard
      taskNumber={3606}
      draftId="slack-x"
      kind="slack"
      meta={{ ...base, channel: 'U0EXAMPLEAA' } as never}
      onSend={async () => {}}
    />,
  )
  expect(screen.queryByText(/#U0EXAMPLEAA/)).toBeNull()
  expect(screen.getByText('U0EXAMPLEAA')).toBeTruthy()
})

it('a server-resolved channel keeps its #', () => {
  stubFetch()
  render(
    <EditableChatDraftCard
      taskNumber={3606}
      draftId="slack-x"
      kind="slack"
      meta={{ ...base, channel: 'C0EXAMPLEQA',
        _target: { label: 'qa', kind: 'channel', raw: 'C0EXAMPLEQA' } } as never}
      onSend={async () => {}}
    />,
  )
  expect(screen.getByText('#qa')).toBeTruthy()
})

// A draft addressed to a channel can be retargeted to one person: the Send-to
// picker must search PEOPLE as well as channels and group DMs, and picking one must
// PATCH {to: email} so the server clears the old channel and DMs that person.
it('the Send-to picker finds a person and retargets the draft to them', async () => {
  const calls: { url: string; init?: RequestInit }[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url: String(url), init })
    if (String(url).includes('/contacts?q=')) {
      return new Response(JSON.stringify({ contacts: [
        { name: 'Finley Example', email: 'finley.example@example.com', source: 'org' }] }), { status: 200 })
    }
    if (String(url).includes('/slack/channels')) {
      return new Response(JSON.stringify({ channels: [
        { id: 'C0GROUP', name: 'Alex Example, Blair Example, Finley Example', kind: 'group_dm', is_private: true, is_member: true }] }), { status: 200 })
    }
    return new Response(JSON.stringify({ ok: true, draft: {} }), { status: 200 })
  }))
  render(
    <EditableChatDraftCard
      taskNumber={3606}
      draftId="slack-x"
      kind="slack"
      meta={{ ...base, channel: 'C0OTHER',
        _target: { label: 'general', kind: 'channel', raw: 'C0OTHER' } } as never}
      onSend={async () => {}}
    />,
  )
  fireEvent.click(screen.getByText('#general'))
  fireEvent.change(screen.getByLabelText(/Search people/), { target: { value: 'Finley' } })
  const person = await screen.findByText('Person')
  fireEvent.click(person.closest('button')!)
  await waitFor(() => expect(calls.some(c => c.init?.method === 'PATCH'
    && String(c.init.body).includes('finley.example@example.com'))).toBe(true))
  await waitFor(() => expect(screen.getByText('Finley Example')).toBeTruthy())
})
