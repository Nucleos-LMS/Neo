/**
 * A fast-lane jump NEVER reaches the brain.
 *
 * The real HandsFreeProvider needs a mic, an AudioContext and ASR to get an
 * utterance in, so this test drives its fast-lane step (lib/fastLane), with
 * the REAL useVoiceThreads hook behind it, the way processUtterance does: the
 * step first, and onSend only when the step did not handle it. The source pins
 * below fail if the provider stops wiring the step that way, or if it starts
 * calling send before the step answers.
 */
import { describe, expect, it, vi, beforeEach } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import type { ReactNode } from 'react'

import { fastLaneStep } from '../lib/fastLane'

const postHandsFreeIntent = vi.fn()
vi.mock('../lib/api', () => ({
  postHandsFreeIntent: (...a: unknown[]) => postHandsFreeIntent(...a),
  getTasks: () => Promise.resolve({ tasks: [{ task_number: 10, title: 'Here' }] }),
  getVoiceOpenCards: () => Promise.resolve({ tasks: [] }),
  getThreadCard: () => Promise.reject(new Error('404')),
}))

import { useVoiceThreads } from '../hooks/useVoiceThreads'

const wrapper = ({ children }: { children: ReactNode }) => (
  <MemoryRouter initialEntries={['/tasks/10']}>{children}</MemoryRouter>
)

/** What processUtterance does with an utterance nothing local took. */
async function providerTail(
  intent: Parameters<typeof fastLaneStep>[0], text: string,
  onSend: (t: string) => void, hold = { current: false }, route = vi.fn(),
) {
  const say = vi.fn()
  const jumped = await fastLaneStep(intent, text, { say, buffer: '' }, hold, route)
  if (jumped) return { say, route }
  onSend(text)
  return { say, route }
}

beforeEach(() => { postHandsFreeIntent.mockReset() })

describe('fast lane, in front of the brain', () => {
  it('a confident jump shows the card and asks; onSend is never called', async () => {
    postHandsFreeIntent.mockResolvedValue({
      intent: 'goto', task: 2294, title: 'Voice mode', confidence: 0.9,
      candidates: [{ task: 2294, title: 'Voice mode' }],
    })
    const { result } = renderHook(() => useVoiceThreads(10), { wrapper })
    const onSend = vi.fn()
    let r: Awaited<ReturnType<typeof providerTail>> | undefined
    await act(async () => {
      r = await providerTail(result.current.onVoiceIntent,
        'Cool. And can you jump over to the task where we were doing the voice mode', onSend)
    })
    expect(onSend).not.toHaveBeenCalled()
    expect(r!.say).toHaveBeenCalledWith('Task 2294, Voice mode. Jump there?')
    expect(r!.route).toHaveBeenCalledWith('fast_intent', expect.objectContaining({ result: 'goto', handled: true, task: 2294 }))
    expect(result.current.jumpCard).toMatchObject({ task: 2294 })
  })

  it('intent none: the words go to the brain exactly as before', async () => {
    postHandsFreeIntent.mockResolvedValue({ intent: 'none', confidence: 0 })
    const { result } = renderHook(() => useVoiceThreads(10), { wrapper })
    const onSend = vi.fn()
    await act(async () => { await providerTail(result.current.onVoiceIntent, 'jump in with your view on the deck', onSend) })
    expect(onSend).toHaveBeenCalledWith('jump in with your view on the deck')
  })

  it('no move word: no call at all, no trace, straight through', async () => {
    const { result } = renderHook(() => useVoiceThreads(10), { wrapper })
    const onSend = vi.fn()
    let r: Awaited<ReturnType<typeof providerTail>> | undefined
    await act(async () => { r = await providerTail(result.current.onVoiceIntent, 'what did Shiloh say about pricing', onSend) })
    expect(postHandsFreeIntent).not.toHaveBeenCalled()
    expect(r!.route).not.toHaveBeenCalled()
    expect(onSend).toHaveBeenCalledOnce()
  })

  it('a throwing fast lane never eats the words', async () => {
    const onSend = vi.fn()
    const { route } = await providerTail(() => Promise.reject(new Error('boom')), 'go to the voice one', onSend)
    expect(onSend).toHaveBeenCalledWith('go to the voice one')
    expect(route).toHaveBeenCalledWith('fast_intent', expect.objectContaining({ handled: false, result: 'error: boom' }))
  })

  it('holds auto-send while it is asking, and lets go after', async () => {
    const hold = { current: false }
    let seen: boolean | null = null
    const intent = async () => { seen = hold.current; return { handled: false, ms: 1, result: 'none' } }
    await providerTail(intent, 'go to the voice one', vi.fn(), hold)
    expect(seen).toBe(true)
    expect(hold.current).toBe(false)
  })
})

describe('HandsFreeProvider wires the step in front of the brain', () => {
  const src = readFileSync(resolve(__dirname, 'HandsFreeProvider.tsx'), 'utf8')
  const body = src.slice(src.indexOf('const processUtterance = useCallback('), src.indexOf('const endUtterance = useCallback('))

  it('the step is awaited before the words are parsed, buffered or sent; a jump returns', () => {
    const step = body.indexOf('await fastLaneStep(onVoiceIntentRef.current')
    expect(step).toBeGreaterThan(0)
    const guard = body.slice(step).match(/if \(jumped\) \{\s*floorRef\.current = false\s*return\s*\}/)
    expect(guard).not.toBeNull()
    const guardAt = step + (guard!.index ?? 0)
    for (const later of ['const parsed: Utterance | null = parseUtterance(text)', 'bufferRef.current = next', 'finishSend(next']) {
      expect(body.indexOf(later)).toBeGreaterThan(guardAt)
    }
    // ...and it holds the provider's own hold flag (the auto-send loop's).
    expect(body.slice(step, step + 200)).toContain('intentHoldRef')
  })

  it('auto-send waits while the fast lane is asking', () => {
    expect(src).toMatch(/!typedRef\.current && !intentHoldRef\.current/)
    expect(src).toMatch(/typed: typedRef\.current \|\| intentHoldRef\.current/)
  })
})
