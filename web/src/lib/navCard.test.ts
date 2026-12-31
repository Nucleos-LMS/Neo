import { describe, it, expect } from 'vitest'
import type { Msg } from './api'
import {
  AUTO_NAV_FRESH_MS, AUTO_NAV_QUIET_MS, AUTO_NAV_STORE_KEY,
  askSpeech, autoNavDone, autoNavKey, claimAutoNav, classifyNavReply, isDeicticGo, navCardTarget,
  shouldAutoNav, stepAutoNav, trackFresh, type AutoNavView,
} from './navCard'

const NOW = 1_800_000_000_000
const card = (id: number, task: number, extra: Record<string, unknown> = {}, ageMs = 0): Msg => ({
  id,
  kind: 'draft',
  draft_id: `thread-${task}`,
  created_at: Math.floor((NOW - ageMs) / 1000),
  draft_meta: { type: 'thread', task, navigate: true, ...extra } as unknown as Msg['draft_meta'],
})

function memStore() {
  const m = new Map<string, string>()
  return { getItem: (k: string) => m.get(k) ?? null, setItem: (k: string, v: string) => void m.set(k, v), m }
}

describe('navCardTarget', () => {
  it('is the target of a navigate:true thread card', () => {
    expect(navCardTarget({ type: 'thread', task: 42, navigate: true }, 7)).toBe(42)
  })
  it('a plain hub card (no navigate) never navigates', () => {
    expect(navCardTarget({ type: 'thread', task: 42 }, 7)).toBeNull()
    // Only a real boolean: the server strips the flag when the target is not
    // readable, and a stringly "true" is not the server's word.
    expect(navCardTarget({ type: 'thread', task: 42, navigate: 'true' }, 7)).toBeNull()
  })
  it('never for this thread, a junk target or another card type', () => {
    expect(navCardTarget({ type: 'thread', task: 7, navigate: true }, 7)).toBeNull()
    expect(navCardTarget({ type: 'thread', task: 'abc', navigate: true }, 7)).toBeNull()
    expect(navCardTarget({ type: 'thread', task: -3, navigate: true }, 7)).toBeNull()
    expect(navCardTarget({ type: 'email', task: 42, navigate: true }, 7)).toBeNull()
    expect(navCardTarget(undefined, 7)).toBeNull()
  })
  it('asks before it goes — a short title, then "Jump there?"', () => {
    expect(askSpeech(3741, 'iOS app')).toBe('Task 3741, iOS app. Jump there?')
    expect(askSpeech(3741, '')).toBe('Task 3741. Jump there?')
  })
})

describe('trackFresh — only cards that arrive DURING this session', () => {
  it('the first load is history: nothing fresh', () => {
    const r = trackFresh(null, [card(1, 42)], NOW)
    expect(r.fresh).toEqual([])
    expect(r.seen.has(1)).toBe(true)
  })
  it('a row new since the baseline is fresh', () => {
    const base = trackFresh(null, [card(1, 42)], NOW).seen
    const r = trackFresh(base, [card(1, 42), card(2, 43)], NOW)
    expect(r.fresh.map(m => m.id)).toEqual([2])
  })
  it('a re-render / reconnect replay of the same rows is not fresh', () => {
    const base = trackFresh(null, [card(1, 42)], NOW).seen
    const once = trackFresh(base, [card(1, 42), card(2, 43)], NOW)
    const again = trackFresh(once.seen, [card(1, 42), card(2, 43)], NOW + 5000)
    expect(again.fresh).toEqual([])
  })
  it('an old row first seen late (older page, replay) is history', () => {
    const base = trackFresh(null, [card(5, 42)], NOW).seen
    const r = trackFresh(base, [card(2, 43, {}, AUTO_NAV_FRESH_MS + 1000), card(5, 42)], NOW)
    expect(r.fresh).toEqual([])
  })
  it('a row with no timestamp is never treated as fresh', () => {
    const base = trackFresh(null, [], NOW).seen
    const m = { ...card(9, 42), created_at: undefined }
    expect(trackFresh(base, [m], NOW).fresh).toEqual([])
  })
})

describe('once-only', () => {
  it('a card claims its auto-navigation exactly once per session', () => {
    const s = memStore()
    const k = autoNavKey(7, card(2, 43))
    expect(autoNavDone(s, k)).toBe(false)
    expect(claimAutoNav(s, k)).toBe(true)
    expect(autoNavDone(s, k)).toBe(true)
    expect(claimAutoNav(s, k)).toBe(false)
    expect(JSON.parse(s.m.get(AUTO_NAV_STORE_KEY)!)).toEqual([k])
  })
  it('a different row of the same card is a new ask', () => {
    expect(autoNavKey(7, card(2, 43))).not.toBe(autoNavKey(7, card(3, 43)))
  })
  it('survives a corrupt store and no store', () => {
    const s = memStore()
    s.m.set(AUTO_NAV_STORE_KEY, '{nope')
    expect(autoNavDone(s, 'k')).toBe(false)
    expect(claimAutoNav(s, 'k')).toBe(true)
    expect(claimAutoNav(null, 'k')).toBe(true)
  })
})

describe('shouldAutoNav — hands-free gating', () => {
  const ok = { target: 43, handsFree: true, fresh: true, done: false }
  it('fresh + hands-free + never done + real target → yes', () => {
    expect(shouldAutoNav(ok)).toBe(true)
  })
  it('each condition alone blocks it', () => {
    expect(shouldAutoNav({ ...ok, handsFree: false })).toBe(false)
    expect(shouldAutoNav({ ...ok, fresh: false })).toBe(false)
    expect(shouldAutoNav({ ...ok, done: true })).toBe(false)
    expect(shouldAutoNav({ ...ok, target: null })).toBe(false)
  })
})

describe('classifyNavReply', () => {
  it.each(['cancel', 'Stay.', 'stay here', 'no, stay', 'never mind', "don't", 'not now'])('%s → cancel', s => {
    expect(classifyNavReply(s)).toBe('cancel')
  })
  it.each(['yes', 'go', 'go ahead', 'Open it.', "let's go", 'yeah take me there'])('%s → go', s => {
    expect(classifyNavReply(s)).toBe('go')
  })
  it.each(['', 'stay on top of the budget thread', 'what is the status here'])('%s → neither', s => {
    expect(classifyNavReply(s)).toBeNull()
  })
})

describe('stepAutoNav — wait, then ASK (never go)', () => {
  const view = (v: Partial<AutoNavView> = {}): AutoNavView =>
    ({ active: true, speaking: false, userTalking: false, ...v })
  const T0 = 1000

  it('asks after ~1s of quiet once Neo stops talking', () => {
    expect(stepAutoNav({ now: T0 + 10, quietSince: T0, view: view() })).toBe('wait')
    expect(stepAutoNav({ now: T0 + AUTO_NAV_QUIET_MS, quietSince: T0, view: view() })).toBe('ask')
  })
  it('never interrupts a reply: waits however long Neo reads (the 2294 jump fired on paragraph 2 of 7)', () => {
    for (const t of [5_000, 20_000, 120_000, 600_000]) {
      expect(stepAutoNav({ now: T0 + t, quietSince: null, view: view({ speaking: true }) })).toBe('wait')
      // Even with a stale quiet stamp from before the read began.
      expect(stepAutoNav({ now: T0 + t, quietSince: T0, view: view({ speaking: true }) })).toBe('wait')
    }
  })
  it('waits while the user is talking', () => {
    expect(stepAutoNav({ now: T0 + 60_000, quietSince: T0, view: view({ userTalking: true }) })).toBe('wait')
  })
  it('turning hands-free off drops it', () => {
    expect(stepAutoNav({ now: T0 + 60_000, quietSince: T0, view: view({ active: false }) })).toBe('off')
  })
  it('no input at all ever yields a jump', () => {
    const steps = new Set<string>()
    for (const active of [true, false]) for (const speaking of [true, false]) for (const userTalking of [true, false])
      for (const q of [null, T0, T0 - 1e9]) for (const now of [T0, T0 + 1e9])
        steps.add(stepAutoNav({ now, quietSince: q, view: { active, speaking, userTalking } }))
    expect([...steps].sort()).toEqual(['ask', 'off', 'wait'])
  })
})

describe('isDeicticGo: a command to go where a card just pointed', () => {
  it.each([
    'Go to the task, please.', 'Can you navigate me there?', 'take me there', 'okay, take me to it',
    'go there', 'jump to that thread', 'switch to that one', 'Yes, go to the thread now',
  ])('%s', t => expect(isDeicticGo(t)).toBe(true))
  it.each([
    'yes', 'go ahead', 'go to the store', 'I went there yesterday', 'what did Shiloh say',
    'Have that thread answer it', 'go to the budget thread', 'go to task 3741',
    'File this as a bug and go there later',
  ])('not: %s', t => expect(isDeicticGo(t)).toBe(false))
})
