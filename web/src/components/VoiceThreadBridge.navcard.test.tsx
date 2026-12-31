import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { useState } from 'react'
import { HandsFreeContext, type HandsFree } from '../lib/handsFree'
import type { Msg } from '../lib/api'
import type { PendingAutoNav } from '../lib/threadNav'
import { AUTO_NAV_STORE_KEY } from '../lib/navCard'
import { requestCarry, resetCarry } from '../lib/voiceCarry'

vi.mock('../lib/api', async orig => ({
  ...(await orig<typeof import('../lib/api')>()),
  getNotifications: vi.fn(() => Promise.resolve({ notifications: [], unread_count: 0 })),
}))

import { VoiceThreadBridge } from './VoiceThreadBridge'

const HUB = 7
const nowSec = () => Math.floor(Date.now() / 1000)
const navCard = (id: number, task: number, extra: Record<string, unknown> = {}): Msg => ({
  id, kind: 'draft', draft_id: `thread-${task}`, created_at: nowSec(),
  draft_meta: { type: 'thread', task, navigate: true, ...extra } as unknown as Msg['draft_meta'],
})
const reply = (id: number): Msg => ({ id, kind: 'message', body: 'On it.', created_at: nowSec() })

function hfValue(over: Partial<HandsFree> = {}): HandsFree {
  return {
    active: true, state: 'listening', currentId: null, buffer: '', interim: '', hearing: false, pending: 0,
    editBuffer: () => {}, sendNow: () => {}, handoff: null, mic: true, error: null,
    start: () => {}, startListening: () => {}, stop: () => {}, ...over,
  }
}

type Harness = {
  setMessages: (m: Msg[]) => void
  setHf: (h: Partial<HandsFree>) => void
  autoNav: () => PendingAutoNav | null
}

function mount(initial: Msg[], hfInit: Partial<HandsFree> = {}) {
  const said: string[] = []
  const h = {} as Harness
  function Host() {
    const [messages, setMessages] = useState(initial)
    const [hf, setHf] = useState(hfValue(hfInit))
    const [autoNav, setAutoNav] = useState<PendingAutoNav | null>(null)
    h.setMessages = setMessages
    h.setHf = p => setHf(prev => ({ ...prev, ...p }))
    h.autoNav = () => autoNav
    return (
      <HandsFreeContext.Provider value={hf}>
        <VoiceThreadBridge
          taskNumber={HUB}
          ready
          addItems={items => said.push(...items.map(i => i.text))}
          loadTasks={() => Promise.resolve([])}
          messages={messages}
          autoNav={autoNav}
          setAutoNav={setAutoNav}
        />
      </HandsFreeContext.Provider>
    )
  }
  const r = render(<Host />)
  return { said, h, r }
}

describe('navigation card auto-click (VoiceThreadBridge)', () => {
  beforeEach(() => { vi.useFakeTimers(); sessionStorage.clear() })
  afterEach(() => { vi.useRealTimers(); sessionStorage.clear() })

  it('a card that ARRIVES mid-reply is silent until Neo is done, then ASKS — it never jumps', () => {
    const { said, h } = mount([reply(1)])
    act(() => h.setHf({ state: 'speaking', currentId: '2' }))
    act(() => h.setMessages([reply(1), reply(2), navCard(3, 3741, { title: 'iOS app' })]))
    expect(said).toEqual([])
    expect(h.autoNav()?.phase).toBe('armed')
    // A long reply: nothing is said or done over the top of it.
    act(() => { vi.advanceTimersByTime(60_000) })
    expect(said).toEqual([])
    expect(h.autoNav()?.phase).toBe('armed')
    // Reply finished (or barged) → a beat of quiet → the offer.
    act(() => h.setHf({ state: 'listening', currentId: null }))
    act(() => { vi.advanceTimersByTime(600) })
    expect(said).toEqual([])
    act(() => { vi.advanceTimersByTime(800) })
    expect(said).toEqual(['Task 3741, iOS app. Jump there?'])
    expect(h.autoNav()).toMatchObject({ target: 3741, phase: 'ask' })
    // No answer: the offer lapses and nothing happened.
    act(() => { vi.advanceTimersByTime(25_000) })
    expect(h.autoNav()).toBeNull()
    expect(said).toHaveLength(1)
  })

  it('a card already in the thread when it loads (history) never auto-navigates', () => {
    const { said, h } = mount([reply(1), navCard(2, 3741)])
    // A re-render / reconnect replay of the same rows.
    act(() => h.setMessages([reply(1), navCard(2, 3741)]))
    act(() => { vi.advanceTimersByTime(30_000) })
    expect(said).toEqual([])
    expect(h.autoNav()?.phase ?? null).not.toBe('ask')
  })

  it('hands-free off: the card just sits there with its button', () => {
    const { said, h } = mount([reply(1)], { active: false, state: 'off' })
    act(() => h.setMessages([reply(1), navCard(2, 3741)]))
    act(() => { vi.advanceTimersByTime(30_000) })
    expect(said).toEqual([])
    expect(h.autoNav()?.phase ?? null).not.toBe('ask')
  })

  it('a plain hub card (no navigate flag) is never offered', () => {
    const { said, h } = mount([reply(1)])
    act(() => h.setMessages([reply(1), navCard(2, 3741, { navigate: undefined })]))
    act(() => { vi.advanceTimersByTime(30_000) })
    expect(said).toEqual([])
    expect(h.autoNav()).toBeNull()
  })

  it('talking over it: waits for the user to finish, then asks', () => {
    const { said, h } = mount([reply(1)])
    act(() => h.setMessages([reply(1), navCard(2, 3741)]))
    act(() => h.setHf({ hearing: true }))
    act(() => { vi.advanceTimersByTime(10_000) })
    expect(said).toEqual([])
    expect(h.autoNav()?.phase).toBe('armed')
    act(() => h.setHf({ hearing: false }))
    act(() => { vi.advanceTimersByTime(600) })
    expect(said).toEqual([])
    act(() => { vi.advanceTimersByTime(800) })
    expect(said).toEqual(['Task 3741. Jump there?'])
    expect(h.autoNav()?.phase).toBe('ask')
  })

  it('each card auto-navigates at most once — a remount of the thread does not repeat it', () => {
    const first = mount([reply(1)])
    act(() => first.h.setMessages([reply(1), navCard(2, 3741)]))
    expect(JSON.parse(sessionStorage.getItem(AUTO_NAV_STORE_KEY) || '[]')).toHaveLength(1)
    first.r.unmount()
    // Back in the hub; the same row shows up as "new" to a fresh mount whose
    // first page happened to miss it.
    const second = mount([reply(1)])
    act(() => second.h.setMessages([reply(1), navCard(2, 3741)]))
    act(() => { vi.advanceTimersByTime(30_000) })
    expect(second.said).toEqual([])
  })

  it('arriving by a switch: the new thread resumes via arrive() and says where you are', async () => {
    resetCarry()
    requestCarry(3740, HUB)
    const startListening = vi.fn()
    const arrive = vi.fn()
    const { said } = mount([reply(1)], { active: false, state: 'off', startListening, arrive })
    expect(arrive).toHaveBeenCalledTimes(1)
    expect(startListening).not.toHaveBeenCalled()
    await act(async () => { await Promise.resolve() })
    expect(said.length).toBe(1)
    expect(said[0]).toMatch(/7/)
    expect(said[0]).toMatch(/read the last message\?/i)
    resetCarry()
  })

  it('an older provider without arrive() still resumes with startListening', () => {
    resetCarry()
    requestCarry(3740, HUB)
    const startListening = vi.fn()
    mount([reply(1)], { active: false, state: 'off', startListening })
    expect(startListening).toHaveBeenCalledTimes(1)
    resetCarry()
  })
})
