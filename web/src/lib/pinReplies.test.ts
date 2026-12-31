import { describe, expect, it } from 'vitest'
import { pinRepliesUnderSource } from './pinReplies'

const msg = (id: number, kind = 'message') => ({ id, kind })
const card = (id: number, draft_id: string, reply_to?: string) => ({
  id, kind: 'draft', draft_id, draft_meta: reply_to ? { reply_to } : {},
})

describe('pinRepliesUnderSource', () => {
  it('moves a reply draft directly under the card it answers', () => {
    const rows = [card(1, 'recvA'), card(2, 'recvB'), msg(3), card(4, 'r1', 'recvA')]
    expect(pinRepliesUnderSource(rows).map(r => r.id)).toEqual([1, 4, 2, 3])
  })
  it('leaves a reply in place when its source is not loaded', () => {
    const rows = [msg(1), card(2, 'r1', 'gone')]
    expect(pinRepliesUnderSource(rows).map(r => r.id)).toEqual([1, 2])
  })
  it('is a no-op when nothing is a reply', () => {
    const rows = [msg(1), card(2, 'x')]
    expect(pinRepliesUnderSource(rows)).toBe(rows)
  })
})
