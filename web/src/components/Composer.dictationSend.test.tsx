import { act, render } from '@testing-library/react'
import { forwardRef, useImperativeHandle } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// The real MicButton needs getUserMedia; this stand-in exposes its callbacks so
// the test can play a dictation take into the composer.
type MicProps = {
  onFinal?: (t: string) => void
  onInterim?: (t: string) => void
  onTranscript: (t: string, live?: string) => void
  onTakeEnd?: () => void
  onActiveChange?: (a: boolean) => void
}
const mic: { props: MicProps | null; active: boolean; flush: () => Promise<void> } = {
  props: null,
  active: false,
  flush: async () => {},
}
vi.mock('./MicButton', () => ({
  MicButton: forwardRef<unknown, MicProps>(function MicStub(props, ref) {
    mic.props = props
    useImperativeHandle(ref, () => ({
      isActive: () => mic.active,
      flush: async () => {
        await mic.flush()
        mic.active = false
        props.onTakeEnd?.()
      },
    }))
    return null
  }),
}))
vi.mock('../lib/api', () => ({
  getParticipants: vi.fn(async () => []),
  addParticipant: vi.fn(),
  getMe: vi.fn(async () => ({ email: 'owner@example.com' })),
  searchContacts: vi.fn(async () => []),
}))

import { Composer } from './Composer'

describe('Composer: a spoken "Send." ends the dictation and sends', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    mic.active = true
    mic.flush = async () => {}
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('sends after a beat of quiet, without the word', async () => {
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    act(() => mic.props!.onFinal!('Find a window after lunch tomorrow.'))
    act(() => mic.props!.onFinal!('Cool. Thanks. Send.'))
    expect(onSend).not.toHaveBeenCalled()
    await act(async () => { await vi.advanceTimersByTimeAsync(1300) })
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(onSend.mock.calls[0][0]).toBe('Find a window after lunch tomorrow. Cool. Thanks.')
  })

  it('more words cancel it — "Send." was mid-thought', async () => {
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    act(() => mic.props!.onFinal!('Ask him which one. Send.'))
    await act(async () => { await vi.advanceTimersByTimeAsync(500) })
    act(() => mic.props!.onInterim!('or actually'))
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(onSend).not.toHaveBeenCalled()
  })

  it('send inside a sentence is just a word', async () => {
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    act(() => mic.props!.onFinal!("Tell him I'll send it"))
    await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
    expect(onSend).not.toHaveBeenCalled()
  })

  it('tapping Stop after saying it sends right away', async () => {
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    mic.active = false
    act(() => mic.props!.onTranscript('Ship the deck. Send it.', ''))
    await act(async () => { mic.props!.onTakeEnd!() })
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(onSend.mock.calls[0][0]).toBe('Ship the deck.')
  })

  it('the flushed clip transcript is stripped too, and sends once', async () => {
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    // Live dropped the tail; the clip transcript arrives during the flush.
    mic.flush = async () => { mic.props!.onTranscript('Ship the deck today. Send.', 'Ship the deck. Send.') }
    act(() => mic.props!.onFinal!('Ship the deck. Send.'))
    await act(async () => { await vi.advanceTimersByTimeAsync(1300) })
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(onSend.mock.calls[0][0]).toBe('Ship the deck today.')
  })

  it('"Send." alone sends nothing', async () => {
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    act(() => mic.props!.onFinal!('Send.'))
    await act(async () => { await vi.advanceTimersByTimeAsync(1300) })
    expect(onSend).not.toHaveBeenCalled()
  })
})
