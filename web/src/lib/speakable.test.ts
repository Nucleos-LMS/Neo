import { describe, expect, it } from 'vitest'
import { speakableItems, openCardId } from './speakable'
import type { Msg } from './api'

function msg(partial: Partial<Msg>): Msg {
  return { id: 1, kind: 'message', body: '', ...partial }
}

describe('speakableItems', () => {
  it('skips a fired reminder — hands-free auto-playback must not read Neo\'s own check-in pings', () => {
    const items = speakableItems([
      msg({ id: 1, is_reminder: true, body: '⏰ **Reminder:** check on the batch job' }),
    ])
    expect(items).toEqual([])
  })

  it('still reads an ordinary Neo message in the same thread', () => {
    const items = speakableItems([
      msg({ id: 1, is_reminder: true, body: '⏰ **Reminder:** check on the batch job' }),
      msg({ id: 2, body: 'The batch job finished.' }),
    ])
    expect(items).toEqual([{ id: '2', text: 'The batch job finished.' }])
  })
})

describe('openCardId — which read-aloud item is a card voice can operate', () => {
  it('an open email draft, an unanswered action, an unconfirmed connect/secret', () => {
    expect(openCardId(msg({ kind: 'draft', draft_id: 'AAMk1', draft_meta: { type: 'email', subject: 's' } as never }))).toBe('AAMk1')
    expect(openCardId(msg({ kind: 'action_confirm', action_id: 'a1' } as Partial<Msg>))).toBe('a1')
    expect(openCardId(msg({ kind: 'connect', draft_id: 'c1' }))).toBe('c1')
    expect(openCardId(msg({ kind: 'secret', draft_id: 's1' }))).toBe('s1')
  })
  it('nothing that is done, received or structural', () => {
    expect(openCardId(msg({ kind: 'draft', draft_id: 'd', draft_meta: { type: 'email', sent: true } as never }))).toBeNull()
    expect(openCardId(msg({ kind: 'draft', draft_id: 'd', draft_meta: { type: 'email', from: 'mailbox942@mail.example' } as never }))).toBeNull()
    expect(openCardId(msg({ kind: 'draft', draft_id: 'd', draft_meta: { type: 'selfmod', approved_by: 'n' } as never }))).toBeNull()
    expect(openCardId(msg({ kind: 'draft', draft_id: 'd', draft_meta: { type: 'progress' } as never }))).toBeNull()
    expect(openCardId(msg({ kind: 'action_confirm', action_id: 'a', confirmed: true } as Partial<Msg>))).toBeNull()
    expect(openCardId(msg({ kind: 'connect', draft_id: 'c', confirmed: true }))).toBeNull()
    expect(openCardId(msg({ body: 'plain' }))).toBeNull()
  })
  it('speakableItems tags an open card with its draftId so its options get read', () => {
    const items = speakableItems([msg({ id: 7, kind: 'draft', draft_id: 'AAMk1', draft_meta: { type: 'email', to: ['mailbox943@mail.example'], subject: 'Hi', body: 'Yo' } as never })])
    expect(items).toHaveLength(1)
    expect(items[0].draftId).toBe('AAMk1')
  })
  it('a connect card is announced (and needs the screen downstream)', () => {
    const items = speakableItems([msg({ id: 8, kind: 'connect', draft_id: 'c1', draft_meta: { app: 'HubSpot' } as never })])
    expect(items[0]?.draftId).toBe('c1')
    expect(items[0]?.text).toMatch(/connect card/i)
  })
})
