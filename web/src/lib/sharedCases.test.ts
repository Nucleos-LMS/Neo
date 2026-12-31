import { readFileSync } from 'node:fs'
import { expect, it } from 'vitest'
import { eventFacts, lengthInWords } from './eventFacts'
import { mailDomain, mailPeople } from './mailAddress'

// The same lists the server's readers are tested with: a card can only name
// what is really used while both sides give these same answers.
const cases = (name: string) =>
  JSON.parse(readFileSync(`${process.cwd()}/../neo/web/tests/${name}`, 'utf8')).cases as
    { in: unknown; out: unknown }[]

it.each(cases('mail_address_cases.json').map(c => [JSON.stringify(c.in), c] as const))(
  'reads the recipients %s as the server does', (_n, c) => {
    expect(mailPeople(c.in).map(p => p.address)).toEqual(c.out)
  })

it.each(cases('event_card_cases.json').map(c => [JSON.stringify(c.in), c] as const))(
  'reads the invitation %s as the server does', (_n, c) => {
    const f = eventFacts(c.in as Record<string, unknown>)
    expect({ ...f, attendees: f.attendees.map(p => p.address), problem: Boolean(f.problem) }).toEqual(c.out)
  })

it('the domain is the one after the last @', () => {
  expect(mailDomain('Sam@Outside.Example')).toBe('outside.example')
})

it('a length reads as words', () => {
  expect([15, 60, 61, 90, 120].map(lengthInWords)).toEqual(
    ['15 minutes', '1 hour', '1 hour 1 minute', '1 hour 30 minutes', '2 hours'])
})
