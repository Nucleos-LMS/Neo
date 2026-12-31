import { describe, it, expect } from 'vitest'
import type { Msg } from './api'
import { openCards, parseCardCommand, resolveCard, parseConfirm, speakList } from './voiceCards'
import { parseUtterance } from './voiceCommands'

const draft = (id: string, meta: Record<string, unknown>): Msg =>
  ({ id, kind: 'draft', draft_id: id, draft_meta: meta } as unknown as Msg)

const thread: Msg[] = [
  draft('e1', { type: 'email', to: ['robin.abel@example.com'], subject: 'Sample agreement' }),
  draft('e2', { type: 'email', to: ['staff22@example.com'], subject: 'Deck', sent: true }),
  draft('s1', { type: 'selfmod', branch: 'selfmod/handsfree-x-2026-11-18', title: 'Voice card actions' }),
  draft('s2', { type: 'selfmod', branch: 'selfmod/old', approved_by: 'avery@org7.example' }),
  draft('c1', { type: 'cart', title: 'Groceries' }),
  draft('r1', { type: 'email', from: 'someone@x.com', subject: 'received' }),
  draft('b1', { type: 'browser' }),
]

describe('openCards', () => {
  it('lists only cards still waiting on the owner', () => {
    expect(openCards(thread).map(c => c.draftId)).toEqual(['e1', 's1', 'c1'])
  })
  it('marks carts as screen-only', () => {
    expect(openCards(thread).find(c => c.draftId === 'c1')?.screenOnly).toBe(true)
  })
})

describe('parseCardCommand', () => {
  it('reads the list', () => {
    for (const t of ["What's waiting on me?", 'what is still open', 'read me the open cards'])
      expect(parseCardCommand(t)).toEqual({ kind: 'list' })
  })
  it('approves', () => {
    for (const t of ['Approve and ship.', 'approve it', 'ship it', 'Okay, approve and ship it'])
      expect(parseCardCommand(t)).toMatchObject({ kind: 'act', approve: true })
  })
  it('takes ordinals', () => {
    expect(parseCardCommand('send number 2')).toMatchObject({ ordinal: 2 })
    expect(parseCardCommand('send the second one')).toMatchObject({ ordinal: 2 })
    expect(parseCardCommand('approve number one')).toMatchObject({ ordinal: 1, approve: true })
  })
  it('takes a named card', () => {
    expect(parseCardCommand('Send the Robin email.')).toMatchObject({ kind: 'act', approve: false, hint: 'Robin email' })
    expect(parseCardCommand('send that draft')).toMatchObject({ kind: 'act', hint: 'draft' })
  })
  it('leaves ordinary messages alone', () => {
    for (const t of [
      'send Shiloh a note about the deck', 'send it', 'tell Robin I will send the email tomorrow',
      'can you send the email to Robin with the agreement attached and also cc Shiloh',
    ]) expect(parseCardCommand(t)).toBeNull()
  })
  it('bare "send it" stays a composer send (the provider decides about cards)', () => {
    expect(parseUtterance('send it')).toEqual({ kind: 'send', text: '' })
  })
})

describe('resolveCard', () => {
  const open = openCards(thread)
  it('approve picks the approval card', () => {
    expect(resolveCard(open, { approve: true })).toMatchObject({ kind: 'one', card: { draftId: 's1' } })
  })
  it('a name picks the matching card', () => {
    expect(resolveCard(open, { approve: false, hint: 'Robin email' })).toMatchObject({ kind: 'one', card: { draftId: 'e1' } })
    expect(resolveCard(open, { approve: false, hint: 'agreement email' })).toMatchObject({ kind: 'one', card: { draftId: 'e1' } })
    expect(resolveCard(open, { approve: false, hint: 'Kim email' })).toEqual({ kind: 'none' })
  })
  it('ordinals index what was read out, and never a card sent since', () => {
    expect(resolveCard(open, { approve: false, ordinal: 2 }, open)).toMatchObject({ card: { draftId: 's1' } })
    const stale = [...open]
    expect(resolveCard(open.slice(1), { approve: false, ordinal: 1 }, stale)).toEqual({ kind: 'none' })
  })
  it('two candidates means ask, never guess', () => {
    const two = openCards([...thread, draft('e3', { type: 'email', to: ['kim@example.com'], subject: 'Hi' })])
    expect(resolveCard(two, { approve: false, hint: 'email' }).kind).toBe('many')
  })
})

describe('parseConfirm', () => {
  it('only a clear yes confirms', () => {
    for (const t of ['Yes.', 'yes send it', 'confirm', 'go ahead', 'Okay, do it']) expect(parseConfirm(t)).toBe('yes')
    for (const t of ['no', 'cancel', 'wait', 'not yet']) expect(parseConfirm(t)).toBe('no')
    for (const t of ['', 'hmm', 'yes but change the subject first', 'what does it say']) expect(parseConfirm(t)).toBeNull()
  })
})

it('speakList numbers the cards', () => {
  expect(speakList(openCards(thread))).toMatch(/3 cards are waiting on you\. 1: the email to robin abel about Sample agreement\./)
})

import { parseCardCommand as pcc, isApproveSoundalike } from './voiceCards'

it('hears what ASR writes for approve and ship ("A proven ship")', () => {
  expect(pcc('A proven ship.')).toEqual({ kind: 'act', approve: true })
  for (const t of ['A proven ship.', 'approve and ship', 'improve and ship', 'ship it']) expect(isApproveSoundalike(t)).toBe(true)
  expect(isApproveSoundalike('send it')).toBe(false)
})
