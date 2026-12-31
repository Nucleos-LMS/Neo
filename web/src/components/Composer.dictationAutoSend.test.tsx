/* AUTO-SEND IN MIC MODE: setting off = a dictation that ends just
 * sits in the box; on = the Send ring counts down and it sends; typing or a
 * tap cancels it. */
import { act, fireEvent, render, screen } from '@testing-library/react'
import { forwardRef, useImperativeHandle } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

type MicProps = {
  onFinal?: (t: string) => void
  onInterim?: (t: string) => void
  onTranscript: (t: string, live?: string) => void
  onTakeEnd?: () => void
  onActiveChange?: (a: boolean) => void
}
const mic: { props: MicProps | null } = { props: null }
vi.mock('./MicButton', () => ({
  MicButton: forwardRef<unknown, MicProps>(function MicStub(props, ref) {
    mic.props = props
    useImperativeHandle(ref, () => ({ isActive: () => false, flush: async () => {} }))
    return null
  }),
}))
vi.mock('../lib/api', () => ({
  getParticipants: vi.fn(async () => []),
  addParticipant: vi.fn(),
  getMe: vi.fn(async () => ({ email: 'owner@example.com' })),
  searchContacts: vi.fn(async () => []),
}))

const playSentChime = vi.fn(async () => 'webaudio')
vi.mock('../lib/sentChime', async orig => ({
  ...(await orig<typeof import('../lib/sentChime')>()),
  playSentChime: () => playSentChime(),
  primeSentChime: () => {},
}))

import { Composer } from './Composer'
import { cacheDictationAutoSend, shouldArmDictationAutoSend } from '../lib/dictationAutoSend'
import { DICTATION_AUTO_SEND_MS } from '../lib/autoSendCountdown'

/** One whole dictation take: words land, then the take ends. */
function dictate(text: string) {
  act(() => mic.props!.onActiveChange?.(true))
  act(() => mic.props!.onFinal!(text))
  act(() => mic.props!.onActiveChange?.(false))
  act(() => mic.props!.onTakeEnd!())
}

describe('Composer: auto-send in mic mode', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    localStorage.clear()
    playSentChime.mockClear()
  })
  afterEach(() => {
    vi.useRealTimers()
    localStorage.clear()
  })

  it('setting OFF (default): a finished dictation never sends', async () => {
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    dictate('Draft the reply to Toby')
    expect(screen.queryByTestId('autosend-ring')).toBeNull()
    await act(async () => { await vi.advanceTimersByTimeAsync(DICTATION_AUTO_SEND_MS * 3) })
    expect(onSend).not.toHaveBeenCalled()
  })

  it('setting ON: the ring counts down, then it sends', async () => {
    cacheDictationAutoSend(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    dictate('Draft the reply to Toby')
    expect(screen.getByTestId('autosend-ring')).toBeTruthy()
    expect(screen.getByTestId('composer-send').getAttribute('aria-label')).toMatch(/sending automatically/)
    await act(async () => { await vi.advanceTimersByTimeAsync(DICTATION_AUTO_SEND_MS - 100) })
    expect(onSend).not.toHaveBeenCalled()
    await act(async () => { await vi.advanceTimersByTimeAsync(200) })
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(onSend.mock.calls[0][0]).toBe('Draft the reply to Toby')
    expect(screen.queryByTestId('autosend-ring')).toBeNull()
    // A hands-off send says so: the "sent" chime.
    expect(playSentChime).toHaveBeenCalledTimes(1)
  })

  it('typing cancels the countdown', async () => {
    cacheDictationAutoSend(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    dictate('Draft the reply to Toby')
    await act(async () => { await vi.advanceTimersByTimeAsync(1000) })
    const ta = screen.getByRole('textbox') as HTMLTextAreaElement
    fireEvent.change(ta, { target: { value: 'Draft the reply to Toby and Shiloh' } })
    expect(screen.queryByTestId('autosend-ring')).toBeNull()
    await act(async () => { await vi.advanceTimersByTimeAsync(DICTATION_AUTO_SEND_MS * 3) })
    expect(onSend).not.toHaveBeenCalled()
  })

  it('a tap in the composer cancels it', async () => {
    cacheDictationAutoSend(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    dictate('First')
    fireEvent.pointerDown(screen.getByRole('textbox'))
    await act(async () => { await vi.advanceTimersByTimeAsync(DICTATION_AUTO_SEND_MS * 2) })
    expect(onSend).not.toHaveBeenCalled()
  })

  it('tapping Send during the countdown sends once, right away', async () => {
    cacheDictationAutoSend(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    dictate('Ship it')
    const send = screen.getByTestId('composer-send')
    fireEvent.pointerDown(send)
    await act(async () => { fireEvent.click(send) })
    expect(onSend).toHaveBeenCalledTimes(1)
    // A tapped Send needs no earcon.
    expect(playSentChime).not.toHaveBeenCalled()
    // The countdown is over the moment it sent: no ring left filling.
    expect(screen.queryByTestId('autosend-ring')).toBeNull()
    await act(async () => { await vi.advanceTimersByTimeAsync(DICTATION_AUTO_SEND_MS * 2) })
    expect(onSend).toHaveBeenCalledTimes(1)
  })

  it('a new take starting cancels the old countdown', async () => {
    cacheDictationAutoSend(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    dictate('First part')
    await act(async () => { await vi.advanceTimersByTimeAsync(1000) })
    act(() => mic.props!.onActiveChange?.(true))
    await act(async () => { await vi.advanceTimersByTimeAsync(DICTATION_AUTO_SEND_MS * 2) })
    expect(onSend).not.toHaveBeenCalled()
  })

  it('arming rule: setting on, not hands-free, not mid-submit, words present', () => {
    const base = { setting: true, handsFree: false, submitting: false, text: 'hi' }
    expect(shouldArmDictationAutoSend(base)).toBe(true)
    expect(shouldArmDictationAutoSend({ ...base, setting: false })).toBe(false)
    expect(shouldArmDictationAutoSend({ ...base, handsFree: true })).toBe(false)
    expect(shouldArmDictationAutoSend({ ...base, submitting: true })).toBe(false)
    expect(shouldArmDictationAutoSend({ ...base, text: '  ' })).toBe(false)
  })
})

/* Avery: "I'm talking, I stop, and three seconds later nothing's
 * happening." The countdown must start on a PAUSE while the mic is still open,
 * not only after Stop. */
describe('Composer: auto-send on a pause while the mic is open', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    localStorage.clear()
  })
  afterEach(() => {
    vi.useRealTimers()
    localStorage.clear()
  })

  it('setting ON: going quiet mid-take starts the ring and sends, no Stop tap', async () => {
    cacheDictationAutoSend(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    act(() => mic.props!.onActiveChange?.(true))
    act(() => mic.props!.onInterim!('Draft the'))
    act(() => mic.props!.onFinal!('Draft the reply to Toby'))
    act(() => mic.props!.onInterim!(''))
    expect(screen.getByTestId('autosend-ring')).toBeTruthy()
    await act(async () => { await vi.advanceTimersByTimeAsync(DICTATION_AUTO_SEND_MS + 100) })
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(onSend.mock.calls[0][0]).toBe('Draft the reply to Toby')
  })

  it('new words restart the countdown', async () => {
    cacheDictationAutoSend(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    act(() => mic.props!.onActiveChange?.(true))
    act(() => mic.props!.onFinal!('Draft the reply'))
    await act(async () => { await vi.advanceTimersByTimeAsync(DICTATION_AUTO_SEND_MS - 500) })
    act(() => mic.props!.onInterim!('to Toby'))
    await act(async () => { await vi.advanceTimersByTimeAsync(DICTATION_AUTO_SEND_MS - 500) })
    expect(onSend).not.toHaveBeenCalled()
    act(() => mic.props!.onFinal!('to Toby'))
    await act(async () => { await vi.advanceTimersByTimeAsync(DICTATION_AUTO_SEND_MS + 100) })
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(onSend.mock.calls[0][0]).toBe('Draft the reply to Toby')
  })

  it('a repeated identical live guess (silence padding) does not hold the send off', async () => {
    cacheDictationAutoSend(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    act(() => mic.props!.onActiveChange?.(true))
    act(() => mic.props!.onFinal!('Draft the reply'))
    act(() => mic.props!.onInterim!('to Toby'))
    for (let i = 0; i < 8; i++) {
      await act(async () => { await vi.advanceTimersByTimeAsync(500) })
      act(() => mic.props!.onInterim!('to Toby'))
    }
    expect(onSend).toHaveBeenCalledTimes(1)
  })

  it('setting OFF: a pause mid-take never sends', async () => {
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    act(() => mic.props!.onActiveChange?.(true))
    act(() => mic.props!.onFinal!('Draft the reply to Toby'))
    await act(async () => { await vi.advanceTimersByTimeAsync(DICTATION_AUTO_SEND_MS * 3) })
    expect(onSend).not.toHaveBeenCalled()
    expect(screen.queryByTestId('autosend-ring')).toBeNull()
  })
})
