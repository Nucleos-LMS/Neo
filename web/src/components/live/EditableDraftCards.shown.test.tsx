import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

import { EditableChatDraftCard } from './EditableChatDraftCard'
import { EditableEmailDraftCard } from './EditableEmailDraftCard'
import { scheduleDraft, sendDraft } from '../../lib/api'

// A tap approves what this browser displays, so Send and Schedule tell the
// server what that was. The server refuses when the card has become another.

type Call = { url: string; body: Record<string, unknown> }
let calls: Call[] = []

beforeEach(() => {
  calls = []
  vi.stubGlobal('confirm', () => true)
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') calls.push({ url: String(url), body: JSON.parse(String(init.body ?? '{}')) })
    return new Response(JSON.stringify({ ok: true, scheduled_at: 4102444800, sent: false, attachments: [] }), { status: 200 })
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const SLACK = { type: 'slack', body: 'Hi Finley', channel: 'C0OTHER', draft_id: 'slack-x' }
const EMAIL = { type: 'email', to: ['a@org7.example'], subject: 'Numbers', body: 'Three.', draft_id: 'AAMk-1', attachments: [{ name: 'x.pdf' }] }

const slack = (meta: object) => (
  <EditableChatDraftCard taskNumber={1} draftId="slack-x" kind="slack" meta={meta as never}
    onSend={async s => { await sendDraft(1, 'slack-x', s) }} />
)
const email = (meta: object) => (
  <EditableEmailDraftCard taskNumber={1} draftId="AAMk-1" meta={meta as never}
    onSend={async s => { await sendDraft(1, 'AAMk-1', s) }} />
)
const sent = (end: string) => calls.find(c => c.url.endsWith(end))?.body as
  { shown: Record<string, unknown>; snapshot: Record<string, unknown>; send_at?: number } | undefined
const tapSend = () => act(async () => { fireEvent.click(screen.getByRole('button', { name: /^send$/i })) })

it('a chat card sends back the card it displays', async () => {
  render(slack(SLACK))
  await tapSend()
  await waitFor(() => expect(sent('/send')).toBeTruthy())
  expect(sent('/send')!.shown).toEqual(SLACK)
})

it('an email card sends back every served field, its files too', async () => {
  render(email(EMAIL))
  await tapSend()
  await waitFor(() => expect(sent('/send')).toBeTruthy())
  expect(sent('/send')!.shown).toMatchObject(EMAIL)
  expect(sent('/send')!.snapshot).toMatchObject({ to: EMAIL.to, subject: 'Numbers', body: 'Three.' })
  expect('shown' in sent('/send')!.snapshot).toBe(false)
})

it('Schedule sends back the same as Send', async () => {
  render(email(EMAIL))
  fireEvent.click(screen.getByRole('button', { name: /^schedule$/i }))
  const inDialog = screen.getByRole('dialog').querySelectorAll('button')
  await act(async () => {
    fireEvent.click([...inDialog].find(b => /schedule/i.test(b.textContent ?? ''))!)
  })
  await waitFor(() => expect(sent('/schedule')).toBeTruthy())
  expect(sent('/schedule')!.shown).toMatchObject(EMAIL)
  expect(sent('/schedule')!.send_at).toBeGreaterThan(0)
})

it('a reloaded card shows and sends back the newer text', async () => {
  const { rerender } = render(email(EMAIL))
  const newer = { ...EMAIL, subject: 'Other numbers' }
  rerender(email(newer))
  await waitFor(() => expect(screen.getByDisplayValue('Other numbers')).toBeTruthy())
  await tapSend()
  await waitFor(() => expect(sent('/send')).toBeTruthy())
  expect(sent('/send')!.shown).toMatchObject(newer)
  expect(sent('/send')!.snapshot.subject).toBe('Other numbers')
})

it('a call without a card says nothing about one', async () => {
  await scheduleDraft(1, 'd', 4102444800)
  await sendDraft(1, 'd')
  expect(sent('/schedule')).toEqual({ send_at: 4102444800 })
  expect(sent('/send')).toEqual({})
})
