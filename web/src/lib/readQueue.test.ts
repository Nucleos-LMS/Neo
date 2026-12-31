import { describe, it, expect } from 'vitest'
import { nextToRead, pickNextRead, RESUME_STALE_MS } from './readQueue'
import { QUIET_BEFORE_SPEAKING_MS } from './floor'

const free = { speaking: false, interrupted: false, pendingUtterances: 0, buffer: '', quietMs: 10_000 }
const items = [
  { id: '1', text: 'reply' },
  { id: 'voice-say-alert-3741-9', text: 'New in task 3741' },
]

describe('nextToRead — the floor rule applies to cross-thread alerts', () => {
  it('reads the alert when the floor is free and the thread is read', () => {
    expect(nextToRead(items, new Set(['1']), free)?.id).toBe('voice-say-alert-3741-9')
  })
  it('the alert waits behind the thread\'s own unread item', () => {
    expect(nextToRead(items, new Set(), free)?.id).toBe('1')
  })
  it.each([
    ['speaking', { speaking: true }],
    ['interrupted', { interrupted: true }],
    ['transcribing', { pendingUtterances: 1 }],
    ['unsent words', { buffer: 'tell shiloh' }],
    ['spoke a moment ago', { quietMs: QUIET_BEFORE_SPEAKING_MS - 1 }],
  ])('never while the user holds the floor: %s', (_n, over) => {
    expect(nextToRead(items, new Set(['1']), { ...free, ...over })).toBeNull()
  })
  it('nothing unread → null', () => {
    expect(nextToRead(items, new Set(['1', 'voice-say-alert-3741-9']), free)).toBeNull()
  })
})

describe('pickNextRead — a reply cut off by your interjection resumes first', () => {
  const reply = { id: '10', text: 'long reply' }
  const newer = { id: '11', text: 'Neo answering your interjection' }
  const NOW = 1_000_000
  const base = { hasAck: false, items: [reply, newer], spoken: new Set(['10']), floor: free, now: NOW }

  it('interjection: the parked reply resumes BEFORE newer messages', () => {
    const p = pickNextRead({ ...base, parked: { auto: false, offer: false, afterSend: true, parkedAt: NOW - 30_000 } })
    expect(p).toEqual({ kind: 'resume', why: 'interjection' })
  })
  it('noise: resumes at once', () => {
    expect(pickNextRead({ ...base, parked: { auto: true, offer: false } })).toEqual({ kind: 'resume', why: 'noise' })
  })
  it('a cursor parked longer than RESUME_STALE_MS reads the newer item, then offers', () => {
    const parked = { auto: false, offer: false, afterSend: true, parkedAt: NOW - RESUME_STALE_MS - 1 }
    expect(pickNextRead({ ...base, parked })).toEqual({ kind: 'item', item: newer })
    expect(pickNextRead({ ...base, spoken: new Set(['10', '11']), parked })).toEqual({ kind: 'offer' })
  })
  it('navigated away: no barge back in, an offer once caught up', () => {
    const parked = { auto: false, offer: false, afterSend: true, parkedAt: NOW - 1000 }
    expect(pickNextRead({ ...base, parked, navigatedAway: true })).toEqual({ kind: 'item', item: newer })
  })
  it('no RESUME_OFFER for a fresh parked reply: nothing parked = nothing offered', () => {
    expect(pickNextRead({ ...base, spoken: new Set(['10', '11']), parked: null })).toBeNull()
  })
  it('the floor still rules, and an ack still goes first', () => {
    const parked = { auto: true, offer: false }
    expect(pickNextRead({ ...base, parked, floor: { ...free, speaking: true } })).toBeNull()
    expect(pickNextRead({ ...base, parked, hasAck: true })).toEqual({ kind: 'ack' })
  })
})
