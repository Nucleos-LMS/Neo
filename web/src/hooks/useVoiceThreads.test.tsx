import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderHook, waitFor, act } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import type { ReactNode } from 'react'

const getTasks = vi.fn()
const getVoiceOpenCards = vi.fn()
const getThreadCard = vi.fn()
const postHandsFreeIntent = vi.fn()
vi.mock('../lib/api', () => ({
  postHandsFreeIntent: (...a: unknown[]) => postHandsFreeIntent(...a),
  getTasks: (...a: unknown[]) => getTasks(...a),
  getVoiceOpenCards: (...a: unknown[]) => getVoiceOpenCards(...a),
  getThreadCard: (...a: unknown[]) => getThreadCard(...a),
}))

import { useVoiceThreads } from './useVoiceThreads'
import { takeArrival, resetCarry } from '../lib/voiceCarry'

const TASKS = [
  { task_number: 10, title: 'Here', status: 'open' },
  { task_number: 3741, title: 'iOS app', status: 'open' },
  { task_number: 3750, title: 'Their budget', status: 'open', shared_with_me: true },
]

function setup(state?: unknown) {
  let loc: ReturnType<typeof useLocation> | null = null
  const wrapper = ({ children }: { children: ReactNode }) => (
    <MemoryRouter initialEntries={[{ pathname: '/tasks/10', state }]}>{children}</MemoryRouter>
  )
  const hook = renderHook(() => {
    loc = useLocation()
    return useVoiceThreads(10)
  }, { wrapper })
  return { ...hook, loc: () => loc! }
}

describe('useVoiceThreads', () => {
  beforeEach(() => {
    resetCarry()
    getTasks.mockReset().mockResolvedValue({ tasks: TASKS })
    getVoiceOpenCards.mockReset()
    getThreadCard.mockReset().mockRejectedValue(new Error('404'))
    postHandsFreeIntent.mockReset()
  })

  it('ordinary speech is not a command — the provider carries on', () => {
    const { result } = setup()
    const say = vi.fn()
    expect(result.current.onVoiceCommand('I went to task 5 yesterday', { say, buffer: '' })).toBe(false)
    expect(result.current.onVoiceCommand('send it', { say, buffer: '' })).toBe(false)
    expect(say).not.toHaveBeenCalled()
  })

  it('"go to task 3741" navigates in-app with a carry and the back pointer', async () => {
    const { result, loc } = setup()
    const say = vi.fn()
    act(() => { expect(result.current.onVoiceCommand('go to task 3741', { say, buffer: '' })).toBe(true) })
    // An address goes NOW (Avery: "go to task N" must
    // navigate with no tap). The spoken confirm is the arrival line the next
    // thread says ("Now in task 3741, …"), not a "Jump there?" first.
    await waitFor(() => expect(loc().pathname).toBe('/tasks/3741'))
    expect(say).not.toHaveBeenCalledWith(expect.stringMatching(/Jump there\?/))
    expect(loc().state).toEqual({ voiceFrom: 10 })
    expect(takeArrival(3741)).toEqual({ from: 10 })
  })

  it('unsent words block the switch (never lost silently)', async () => {
    const { result, loc } = setup()
    const say = vi.fn()
    act(() => { result.current.onVoiceCommand('go to task 3741', { say, buffer: 'tell shiloh' }) })
    await waitFor(() => expect(say).toHaveBeenCalled())
    expect(say.mock.calls[0][0]).toMatch(/unsent message/)
    expect(loc().pathname).toBe('/tasks/10')
    expect(takeArrival(3741)).toBeNull()
  })

  it('a topic never resolves to a shared thread', async () => {
    const { result, loc } = setup()
    const say = vi.fn()
    act(() => { result.current.onVoiceCommand('go to the budget thread', { say, buffer: '' }) })
    await waitFor(() => expect(say).toHaveBeenCalled())
    expect(say.mock.calls[0][0]).toMatch(/couldn't find a thread of yours/)
    expect(loc().pathname).toBe('/tasks/10')
  })

  it('"go back" returns to where the switch came from', async () => {
    const { result, loc } = setup({ voiceFrom: 3741 })
    expect(result.current.from).toBe(3741)
    act(() => { result.current.onVoiceCommand('go back', { say: vi.fn(), buffer: '' }) })
    await waitFor(() => expect(loc().pathname).toBe('/tasks/3741'))
    expect(loc().state).toEqual({ voiceFrom: 10 })
  })

  it('"what\'s waiting on me everywhere" lists, then "go to number 2" opens that thread', async () => {
    getVoiceOpenCards.mockResolvedValue({ tasks: [
      { task_number: 3741, title: 'iOS app', cards: [
        { id: 1, kind: 'draft', draft_id: 'a', draft_meta: { type: 'email', to: ['robin@x.com'], subject: 'Hi' } },
        { id: 2, kind: 'draft', draft_id: 'b', draft_meta: { type: 'slack', channel: 'general' } },
      ] },
    ] })
    const { result, loc } = setup()
    const say = vi.fn()
    act(() => { result.current.onVoiceCommand("what's waiting on me everywhere", { say, buffer: '' }) })
    await waitFor(() => expect(say).toHaveBeenCalled())
    expect(say.mock.calls[0][0]).toMatch(/^2 cards are waiting on you, in 1 thread\. Number 1, task 3741, iOS app: the email to robin/)
    act(() => { result.current.onVoiceCommand('go to number 2', { say, buffer: '' }) })
    await waitFor(() => expect(say).toHaveBeenLastCalledWith('Task 3741, iOS app. Jump there?'))
    act(() => { result.current.onNavAnswer('jump', { say, buffer: '' }) })
    await waitFor(() => expect(loc().pathname).toBe('/tasks/3741'))
  })

  // --- jump cards (lib/navCard): the spoken answer to "Opening task N." ---

  const arm = (r: { current: ReturnType<typeof useVoiceThreads> }) =>
    act(() => r.current.setAutoNav({ key: '10:5:thread-3741', target: 3741, phase: 'armed' }))

  it('"stay" / "cancel" stands a pending card down and says so', () => {
    const { result, loc } = setup()
    arm(result)
    const say = vi.fn()
    act(() => { expect(result.current.onVoiceCommand('stay here', { say, buffer: '' })).toBe(true) })
    expect(say).toHaveBeenCalledWith('Okay, staying.')
    expect(result.current.autoNav).toBeNull()
    expect(loc().pathname).toBe('/tasks/10')
  })

  it('"go" on a card that has not asked yet ASKS — it never jumps without the question', async () => {
    const { result, loc } = setup()
    await act(async () => { await result.current.loadTasks() })
    act(() => result.current.setAutoNav({ key: '10:5:thread-3741', target: 3741, phase: 'held' }))
    const say = vi.fn()
    act(() => { expect(result.current.onVoiceCommand('yes', { say, buffer: '' })).toBe(true) })
    expect(say).toHaveBeenCalledWith('Task 3741, iOS app. Jump there?')
    expect(result.current.autoNav?.phase).toBe('ask')
    expect(loc().pathname).toBe('/tasks/10')
    // The card already in the thread shows the question; no second local card.
    expect(result.current.jumpCard).toBeNull()
    // Only the yes to the question moves.
    act(() => { expect(result.current.onNavAnswer('yes', { say, buffer: '' })).toBe(true) })
    await waitFor(() => expect(loc().pathname).toBe('/tasks/3741'))
    expect(takeArrival(3741)).toEqual({ from: 10 })
  })

  // --- a card named a thread and the user asks to go there: "Go to the task,
  // please" / "Can you navigate me there?" must navigate, not reach the brain.

  it('"Go to the task, please" with a card pending goes there now', async () => {
    const { result, loc } = setup()
    arm(result)
    const say = vi.fn()
    act(() => { expect(result.current.onVoiceCommand('Go to the task, please.', { say, buffer: '' })).toBe(true) })
    await waitFor(() => expect(loc().pathname).toBe('/tasks/3741'))
    expect(takeArrival(3741)).toEqual({ from: 10 })
    expect(say).not.toHaveBeenCalled()
  })

  it('"Can you navigate me there?" answers "Jump there?" as a yes', async () => {
    const { result, loc } = setup()
    act(() => result.current.setAutoNav({ key: 'k', target: 3741, phase: 'ask' }))
    act(() => { expect(result.current.onNavAnswer('Can you navigate me there?', { say: vi.fn(), buffer: '' })).toBe(true) })
    await waitFor(() => expect(loc().pathname).toBe('/tasks/3741'))
  })

  it('"take me there" still means the card just dropped by a barge', async () => {
    const { result, loc } = setup()
    arm(result)
    // A barge drops the card ("what did Shiloh say")…
    act(() => { result.current.onVoiceCommand('what did Shiloh say', { say: vi.fn(), buffer: '' }) })
    expect(result.current.autoNav).toBeNull()
    // …and "take me there" a moment later is still about that thread.
    act(() => { expect(result.current.onVoiceCommand('okay, take me there', { say: vi.fn(), buffer: '' })).toBe(true) })
    await waitFor(() => expect(loc().pathname).toBe('/tasks/3741'))
  })

  it('"go there" with no thread named recently is not a command', () => {
    const { result, loc } = setup()
    expect(result.current.onVoiceCommand('go there', { say: vi.fn(), buffer: '' })).toBe(false)
    expect(loc().pathname).toBe('/tasks/10')
  })

  it('"go to the task" with unsent words does not leave', () => {
    const { result, loc } = setup()
    arm(result)
    const say = vi.fn()
    act(() => { result.current.onVoiceCommand('go to the task', { say, buffer: 'tell shiloh' }) })
    expect(say.mock.calls[0][0]).toMatch(/unsent message/)
    expect(loc().pathname).toBe('/tasks/10')
  })

  it('yes to "Jump there?" with unsent words does not leave', () => {
    const { result, loc } = setup()
    act(() => result.current.setAutoNav({ key: 'k', target: 3741, phase: 'ask' }))
    const say = vi.fn()
    act(() => { result.current.onNavAnswer('go', { say, buffer: 'tell shiloh' }) })
    expect(say.mock.calls[0][0]).toMatch(/unsent message/)
    expect(loc().pathname).toBe('/tasks/10')
  })

  it('a hedged number offers the thread you came from, not the literal (2294 "or whatever" meant 2984)', async () => {
    getTasks.mockResolvedValue({ tasks: [
      { task_number: 3740, title: 'Voice mode', status: 'open' },
      { task_number: 2984, title: 'Org24', status: 'open' },
      { task_number: 2294, title: 'Sample recap', status: 'open' },
    ] })
    const { result, loc } = setup({ voiceFrom: 2984 })
    const say = vi.fn()
    act(() => { result.current.onVoiceCommand('Go to task two two nine four or whatever.', { say, buffer: '' }) })
    await waitFor(() => expect(say).toHaveBeenCalled())
    const line = say.mock.calls[0][0] as string
    expect(line).toMatch(/Number 1, task 2984, Org24\./)
    expect(line).toMatch(/Number 2, task 2294, Sample recap\./)
    expect(loc().pathname).toBe('/tasks/10')
    // "number 1" → still the confirm, never a jump.
    act(() => { result.current.onVoiceCommand('number 1', { say, buffer: '' }) })
    await waitFor(() => expect(say).toHaveBeenLastCalledWith('Task 2984, Org24. Jump there?'))
    expect(loc().pathname).toBe('/tasks/10')
  })

  it('anything else is a barge: the jump is over and the words carry on', () => {
    const { result, loc } = setup()
    arm(result)
    let handled = true
    act(() => { handled = result.current.onVoiceCommand('what did Shiloh say', { say: vi.fn(), buffer: '' }) })
    expect(handled).toBe(false)
    expect(result.current.autoNav).toBeNull()
    // A later "yes" meant for something else must not follow the stale card.
    act(() => { handled = result.current.onVoiceCommand('yes', { say: vi.fn(), buffer: '' }) })
    expect(handled).toBe(false)
    expect(loc().pathname).toBe('/tasks/10')
  })

  it('"go to task N" for a task the cached list does not have yet refetches before refusing', async () => {
    const { result, loc } = setup()
    // Warm the cache, then the task gets created.
    await act(async () => { await result.current.loadTasks() })
    getTasks.mockResolvedValue({ tasks: [...TASKS, { task_number: 3800, title: 'Brand new', status: 'open' }] })
    const say = vi.fn()
    act(() => { result.current.onVoiceCommand('go to task 3800', { say, buffer: '' }) })
    await waitFor(() => expect(loc().pathname).toBe('/tasks/3800'))
    expect(say).not.toHaveBeenCalled()
  })

  it('an archived task the list never shows is still reachable when its card endpoint answers', async () => {
    const { result, loc } = setup()
    getThreadCard.mockResolvedValue({ title: 'Old one' })
    const say = vi.fn()
    act(() => { result.current.onVoiceCommand('go to task 1200', { say, buffer: '' }) })
    await waitFor(() => expect(loc().pathname).toBe('/tasks/1200'))
  })

  it('a task neither the list nor the access-checked endpoint knows is refused', async () => {
    const { result, loc } = setup()
    const say = vi.fn()
    act(() => { result.current.onVoiceCommand('go to task 999', { say, buffer: '' }) })
    await waitFor(() => expect(say).toHaveBeenCalled())
    expect(say.mock.calls[0][0]).toMatch(/can't find task 999/)
    expect(loc().pathname).toBe('/tasks/10')
  })

  // --- confirm-then-jump + the fast lane ------------------

  it('the real utterance: "go to task two two nine four or whatever. Was." asks, then "cancel" stays', async () => {
    getTasks.mockResolvedValue({ tasks: [...TASKS, { task_number: 2294, title: 'Voice mode', status: 'open' }] })
    const { result, loc } = setup()
    const say = vi.fn()
    act(() => { expect(result.current.onVoiceCommand('Go to task two two nine four or whatever. Was.', { say, buffer: '' })).toBe(true) })
    await waitFor(() => expect(say).toHaveBeenCalledWith('Task 2294, Voice mode. Jump there?'))
    expect(result.current.autoNav?.phase).toBe('ask')
    act(() => { expect(result.current.onNavAnswer('cancel', { say, buffer: '' })).toBe(true) })
    expect(say).toHaveBeenLastCalledWith('Okay, staying.')
    expect(result.current.autoNav).toBeNull()
    expect(result.current.jumpCard).toBeNull()
    expect(loc().pathname).toBe('/tasks/10')
  })

  it('"go back" still goes at once (no confirm)', async () => {
    const { result, loc } = setup({ voiceFrom: 3741 })
    act(() => { result.current.onVoiceCommand('go back', { say: vi.fn(), buffer: '' }) })
    await waitFor(() => expect(loc().pathname).toBe('/tasks/3741'))
  })

  it('a non-answer to "Jump there?" is not taken; the next command drops the card', async () => {
    getTasks.mockResolvedValue({ tasks: [...TASKS, { task_number: 2294, title: 'Voice mode', status: 'open' }] })
    const { result } = setup()
    const say = vi.fn()
    // A hedged number is still a question.
    act(() => { result.current.onVoiceCommand('go to task 2294 or whatever', { say, buffer: '' }) })
    await waitFor(() => expect(result.current.autoNav?.phase).toBe('ask'))
    expect(result.current.onNavAnswer('what did Shiloh say', { say, buffer: '' })).toBe(false)
    act(() => { expect(result.current.onVoiceCommand('what did Shiloh say', { say, buffer: '' })).toBe(false) })
    expect(result.current.autoNav).toBeNull()
    expect(result.current.jumpCard).toBeNull()
  })

  it('fast lane: a confident topic jump shows the card and asks; "yes" jumps with the carry', async () => {
    postHandsFreeIntent.mockResolvedValue({
      intent: 'goto', task: 2294, title: 'Hands-free voice mode', confidence: 0.9,
      candidates: [{ task: 2294, title: 'Hands-free voice mode' }],
    })
    const { result, loc } = setup()
    const say = vi.fn()
    const text = 'Cool. And can you jump over to the task where we were doing the voice mode'
    // The local parser does not take it...
    expect(result.current.onVoiceCommand(text, { say, buffer: '' })).toBe(false)
    // ...the fast lane does.
    let out: Awaited<ReturnType<typeof result.current.onVoiceIntent>> | null = null
    await act(async () => { out = await result.current.onVoiceIntent(text, { say, buffer: '' }) })
    expect(out).toMatchObject({ handled: true, result: 'goto', task: 2294 })
    expect(postHandsFreeIntent).toHaveBeenCalledWith(text, 10, expect.anything())
    expect(say).toHaveBeenCalledWith('Task 2294, Hands-free voice mode. Jump there?')
    expect(result.current.jumpCard).toMatchObject({ task: 2294 })
    act(() => { result.current.onNavAnswer('yeah', { say, buffer: '' }) })
    await waitFor(() => expect(loc().pathname).toBe('/tasks/2294'))
    expect(takeArrival(2294)).toEqual({ from: 10 })
  })

  it('fast lane: several candidates are read as a numbered list; "number 2" then confirms', async () => {
    postHandsFreeIntent.mockResolvedValue({
      intent: 'goto', confidence: 0.8,
      candidates: [{ task: 3742, title: 'Budget review Q4' }, { task: 3743, title: 'Budget planning 2027' }],
    })
    getTasks.mockResolvedValue({ tasks: [...TASKS, { task_number: 3742, title: 'Budget review Q4' }, { task_number: 3743, title: 'Budget planning 2027' }] })
    const { result, loc } = setup()
    const say = vi.fn()
    await act(async () => { await result.current.onVoiceIntent('take me to the budget one', { say, buffer: '' }) })
    expect(say.mock.calls[0][0]).toMatch(/^I found 2 threads\. Number 1, task 3742, Budget review Q4\. Number 2, task 3743/)
    act(() => { result.current.onVoiceCommand('number 2', { say, buffer: '' }) })
    await waitFor(() => expect(say).toHaveBeenLastCalledWith('Task 3743, Budget planning 2027. Jump there?'))
    act(() => { result.current.onNavAnswer('yes', { say, buffer: '' }) })
    await waitFor(() => expect(loc().pathname).toBe('/tasks/3743'))
  })

  it('fast lane: none, failure and no cue word are all "not handled" (words go to the brain)', async () => {
    const { result } = setup()
    const say = vi.fn()
    postHandsFreeIntent.mockResolvedValue({ intent: 'none', confidence: 0 })
    await expect(result.current.onVoiceIntent('jump in with your thoughts on the deck', { say, buffer: '' }))
      .resolves.toMatchObject({ handled: false, result: 'none' })
    postHandsFreeIntent.mockRejectedValue(new Error('500'))
    await expect(result.current.onVoiceIntent('go to the voice one', { say, buffer: '' }))
      .resolves.toMatchObject({ handled: false, result: 'error' })
    postHandsFreeIntent.mockReset()
    await expect(result.current.onVoiceIntent('what did Shiloh say about pricing', { say, buffer: '' }))
      .resolves.toMatchObject({ handled: false, result: 'skipped' })
    expect(postHandsFreeIntent).not.toHaveBeenCalled()
    expect(say).not.toHaveBeenCalled()
  })

  it('fast lane: a slow answer times out at the cap and is not handled', async () => {
    vi.useFakeTimers()
    try {
      postHandsFreeIntent.mockImplementation(() => new Promise(() => {}))
      const { result } = setup()
      const p = result.current.onVoiceIntent('jump to the voice one', { say: vi.fn(), buffer: '' })
      await vi.advanceTimersByTimeAsync(2600)
      await expect(p).resolves.toMatchObject({ handled: false, result: 'timeout' })
    } finally {
      vi.useRealTimers()
    }
  })
})
