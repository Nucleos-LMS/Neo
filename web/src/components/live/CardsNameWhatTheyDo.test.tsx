// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { DraftCard, DraftCardContainer } from './DraftCard'

// An approval card has to name what its button really does: the address the
// mail goes to, the text the invitation carries, the number the text goes to.
// Sample people only.

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })))
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function live(meta: object, onSend = vi.fn(async () => {})) {
  render(
    <MemoryRouter>
      <DraftCardContainer taskNumber={7} rowId={1} draftId="d-1" meta={meta as never} onSend={onSend} />
    </MemoryRouter>)
  return onSend
}
function plain(meta: object, sent = false) {
  render(<DraftCard meta={meta as never} sending={false} sent={sent} onSend={() => {}} />)
}
const page = () => document.body.textContent ?? ''
const send = () => screen.queryByRole('button', { name: /^send( invite)?$/i })

const MAIL = { type: 'email', subject: 'Plan', body: 'Hello there' }
const TRICK = '"x@corp.example@" <other@outside.example>'

it('the email card shows the whole address of every recipient', () => {
  live({ ...MAIL, to: ['Sam Member <sam@outside.example>'], cc: ['ann@corp.example'] })
  expect(page()).toContain('sam@outside.example')
  expect(page()).toContain('ann@corp.example')
})

it('the plain email card shows addresses too, blind copies included', () => {
  plain({ ...MAIL, to: [{ name: 'Sam Member', email: 'sam@outside.example' }], bcc: ['kim@outside.example'] })
  expect(page()).toContain('sam@outside.example')
  expect(page()).toContain('kim@outside.example')
  expect(send()).toBeTruthy()
})

it('the outside warning names the address the mail goes to', async () => {
  const ask = vi.fn<(q?: string) => boolean>(() => false)
  vi.stubGlobal('confirm', ask)
  const onSend = live({ ...MAIL, to: ['Sam Member <sam@outside.example>'] })
  fireEvent.click(send()!)
  await vi.waitFor(() => expect(ask).toHaveBeenCalled())
  expect(String(ask.mock.calls[0][0])).toContain('sam@outside.example')
  expect(onSend).not.toHaveBeenCalled()
})

it('an address that can be read two ways is shown as written and never sent', async () => {
  const ask = vi.fn(() => true)
  vi.stubGlobal('confirm', ask)
  const onSend = live({ ...MAIL, to: [TRICK] })
  expect(page()).toContain('other@outside.example')
  fireEvent.click(send()!)
  expect(await screen.findByText(/not clear which address/i)).toBeTruthy()
  expect(onSend).not.toHaveBeenCalled()
})

it('the plain email card has no Send for such an address', () => {
  plain({ ...MAIL, to: [TRICK] })
  expect(page()).toMatch(/not clear which address/i)
  expect(send()).toBeNull()
})

it('ordinary mail inside the company still goes out on one tap', async () => {
  // example.com is the sample sender's own domain, so nothing is asked.
  vi.stubGlobal('confirm', vi.fn(() => false))
  const onSend = live({ ...MAIL, to: ['Ann Owner <ann@example.com>'] })
  fireEvent.click(send()!)
  await vi.waitFor(() => expect(onSend).toHaveBeenCalled())
})

const EVENT = {
  title: 'Kickoff', date: '2027-01-12', time: '10:00', duration_min: 90,
  attendees: [{ name: 'Sam Member', email: 'x@outside.example' }],
  description: 'Shown but never sent', body: 'The text that is sent', location: 'Room 4',
}

it.each(['calendar', 'event', 'meeting', 'invite'])(
  'a %s card shows addresses, the sent text and the length', type => {
    live({ type, ...EVENT })
    expect(page()).toContain('Calendar invite')
    expect(page()).toContain('x@outside.example')
    expect(page()).toContain('The text that is sent')
    expect(page()).not.toContain('Shown but never sent')
    expect(page()).toContain('1 hour 30 minutes')
    expect(page()).toContain('Room 4')
    expect(send()).toBeTruthy()
  })

it('an invitation with an unclear attendee cannot be sent, and says why', () => {
  live({ type: 'calendar', ...EVENT, attendees: [TRICK] })
  expect(page()).toMatch(/not clear which address/i)
  expect(send()).toBeNull()
})

it('an ordinary invitation is sent on one tap', async () => {
  const onSend = live({ type: 'calendar', ...EVENT })
  fireEvent.click(send()!)
  await vi.waitFor(() => expect(onSend).toHaveBeenCalled())
})

const TEXT = { type: 'imessage', body: 'On my way' }

it('a text shows the number it goes to; the drafted name is only a claim', () => {
  live({ ...TEXT, to: 'Ann Owner', handle: '+15555550123', _target: { kind: 'text', label: '+15555550123' } })
  expect(page()).toContain('+15555550123')
  expect(page()).toMatch(/The draft calls this “Ann Owner”/)
})

it('a chat id wins over a name, also before the server has resolved it', () => {
  live({ ...TEXT, to: 'Ann Owner', chat_guid: 'iMessage;-;+14155550199' })
  expect(page()).toContain('+14155550199')
})

it('a name the contacts confirm is shown once, with its number', () => {
  live({ ...TEXT, to: 'Sam Member', handle: '+15555550123', _target: { kind: 'text', label: 'Sam Member (+15555550123)' } })
  expect(page()).toContain('Sam Member (+15555550123)')
  expect(page()).not.toMatch(/The draft calls this/)
})

it('an ordinary text still goes out on one tap', async () => {
  const onSend = live({ ...TEXT, handle: '+15555550123' })
  fireEvent.click(screen.getAllByRole('button', { name: /send/i }).at(-1)!)
  await vi.waitFor(() => expect(onSend).toHaveBeenCalled())
})
