/* The search mic must never take the mic from hands-free; the
 * composer's mic still does (lib/micOwner). */
import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const start = vi.fn(async () => true)
const rec = {
  state: 'idle', elapsed: 0, levels: [], error: null,
  start, stop: vi.fn(async () => null), cancel: vi.fn(),
  setTranscribing: vi.fn(), setError: vi.fn(),
}
vi.mock('../hooks/useAudioRecorder', () => ({ useAudioRecorder: () => rec }))
vi.mock('../lib/liveTranscript', () => ({
  openLiveTranscript: () => ({ push() {}, abort() {}, finish: async () => ({ ok: true, text: '' }), text: () => ({ finals: '' }) }),
}))

import { MicButton } from './MicButton'
import { claimMic, micOwner, _resetMicOwner } from '../lib/micOwner'

beforeEach(() => { _resetMicOwner(); start.mockClear() })
afterEach(() => _resetMicOwner())

it('deferToHandsFree: refuses while hands-free holds the mic, and leaves it running', () => {
  const preempt = vi.fn()
  claimMic('handsfree', preempt)
  const onErr = vi.fn()
  render(<MicButton compact deferToHandsFree label="Search by voice" onTranscript={() => {}} onErrorChange={onErr} />)
  fireEvent.click(screen.getByRole('button', { name: 'Search by voice' }))
  expect(preempt).not.toHaveBeenCalled()
  expect(start).not.toHaveBeenCalled()
  expect(micOwner()).toBe('handsfree')
  expect(onErr).toHaveBeenLastCalledWith('Hands-free is using the mic')
})

it('deferToHandsFree: starts normally when hands-free is off', () => {
  render(<MicButton compact deferToHandsFree label="Search by voice" onTranscript={() => {}} />)
  fireEvent.click(screen.getByRole('button', { name: 'Search by voice' }))
  expect(start).toHaveBeenCalledTimes(1)
  expect(micOwner()).toBe('recorder')
})

it('the composer mic (no defer) still preempts hands-free', () => {
  const preempt = vi.fn()
  claimMic('handsfree', preempt)
  render(<MicButton onTranscript={() => {}} />)
  fireEvent.click(screen.getByRole('button', { name: 'Record a voice message' }))
  expect(preempt).toHaveBeenCalled()
  expect(start).toHaveBeenCalledTimes(1)
})

/* Keep listening after auto-send: the composer re-arms through
 * MicHandle.start(), which must never take the mic from hands-free and must
 * report a failed acquire so the loop stops instead of retrying. */
it('MicHandle.start(): refuses (false) while hands-free holds the mic, never preempting it', async () => {
  const preempt = vi.fn()
  claimMic('handsfree', preempt)
  const ref = { current: null as import('./MicButton').MicHandle | null }
  render(<MicButton ref={h => { ref.current = h }} onTranscript={() => {}} />)
  await expect(ref.current!.start()).resolves.toBe(false)
  expect(preempt).not.toHaveBeenCalled()
  expect(start).not.toHaveBeenCalled()
  expect(micOwner()).toBe('handsfree')
})

it('MicHandle.start(): opens the mic when free, and resolves false when the mic is refused', async () => {
  const ref = { current: null as import('./MicButton').MicHandle | null }
  render(<MicButton ref={h => { ref.current = h }} onTranscript={() => {}} />)
  await expect(ref.current!.start()).resolves.toBe(true)
  expect(start).toHaveBeenCalledTimes(1)
  start.mockImplementationOnce(async () => false)
  await expect(ref.current!.start()).resolves.toBe(false)
})

it('keepListening shows the persistent Listening state on the idle mic', () => {
  render(<MicButton keepListening onTranscript={() => {}} />)
  const b = screen.getByRole('button', { name: /Listening/ })
  expect(b.hasAttribute('data-keep-listening')).toBe(true)
})
