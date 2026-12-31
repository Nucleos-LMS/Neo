/* KEEP LISTENING AFTER AUTO-SEND (Avery: "if auto-send is
 * chosen, then it'll keep listening. Kind of like the hands-free mode, but only
 * for listening, not playing back"). With BOTH settings on, an auto-send
 * re-arms the composer mic; Stop, typing, a tap, the page hiding, leaving the
 * thread or a failed mic all end it. Never any TTS. */
import { act, fireEvent, render, screen } from '@testing-library/react'
import { forwardRef, useEffect, useImperativeHandle } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

type MicProps = {
  onFinal?: (t: string) => void
  onInterim?: (t: string) => void
  onTranscript: (t: string, live?: string) => void
  onTakeEnd?: () => void
  onActiveChange?: (a: boolean) => void
  keepListening?: boolean
}
/** A stand-in recorder with the real handle's contract: start() opens a take
 *  (or fails), flush()/Stop end it — words in, then onTakeEnd. */
const mic = {
  props: null as MicProps | null,
  active: false,
  unmounted: 0,
  startOk: true,
  start: vi.fn(async () => {
    if (!mic.startOk) return false
    mic.active = true
    mic.props!.onActiveChange?.(true)
    return true
  }),
  flush: vi.fn(async () => {
    if (!mic.active) return
    mic.active = false
    mic.props!.onActiveChange?.(false)
    mic.props!.onTakeEnd?.()
  }),
}
vi.mock('./MicButton', () => ({
  MicButton: forwardRef<unknown, MicProps>(function MicStub(props, ref) {
    mic.props = props
    useImperativeHandle(ref, () => ({ isActive: () => mic.active, flush: mic.flush, start: mic.start }))
    useEffect(() => () => { mic.active = false; mic.unmounted++ }, [])
    return null
  }),
}))
const tts = { ttsSpeech: vi.fn(), ttsAudioUrl: vi.fn() }
vi.mock('../lib/api', () => ({
  getParticipants: vi.fn(async () => []),
  addParticipant: vi.fn(),
  getMe: vi.fn(async () => ({ email: 'owner@example.com' })),
  searchContacts: vi.fn(async () => []),
  ttsSpeech: (...a: unknown[]) => tts.ttsSpeech(...a),
  // Either TTS entry counts as "spoke" (the first segment streams, P3).
  ttsSpeechFirst: (...a: unknown[]) => tts.ttsSpeech(...a),
  ttsAudioUrl: (...a: unknown[]) => tts.ttsAudioUrl(...a),
}))

import { SENT_SRC } from '../lib/sentChime'
import { Composer } from './Composer'
import { cacheDictationAutoSend, cacheDictationKeepListening, keepListeningApplies } from '../lib/dictationAutoSend'
import { DICTATION_AUTO_SEND_MS } from '../lib/autoSendCountdown'

/** The user taps the mic. */
function userStart() {
  act(() => {
    mic.active = true
    mic.props!.onActiveChange?.(true)
  })
}
/** The user taps Stop on the tray. */
async function userStop() {
  await act(async () => {
    mic.active = false
    mic.props!.onActiveChange?.(false)
    mic.props!.onTakeEnd?.()
  })
}
function say(text: string) {
  act(() => mic.props!.onFinal!(text))
}
async function wait(ms: number) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms) })
}
const speak = vi.fn()
const played: string[] = []
const play = vi.fn(async function (this: HTMLMediaElement) { played.push(this.src) })

describe('Composer: keep listening after auto-send', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    localStorage.clear()
    mic.props = null
    mic.active = false
    mic.unmounted = 0
    mic.startOk = true
    mic.start.mockClear()
    mic.flush.mockClear()
    tts.ttsSpeech.mockClear()
    tts.ttsAudioUrl.mockClear()
    speak.mockClear()
    play.mockClear()
    played.length = 0
    Object.defineProperty(window, 'speechSynthesis', { configurable: true, value: { speak, cancel: vi.fn() } })
    Object.defineProperty(HTMLMediaElement.prototype, 'play', { configurable: true, value: play })
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' })
  })
  afterEach(() => {
    vi.useRealTimers()
    localStorage.clear()
  })

  it('both ON: after the auto-send fires the mic starts a new take, and again after the next', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    userStart()
    expect(mic.props!.keepListening).toBe(true)
    expect(screen.getByTestId('keep-listening-hint')).toBeTruthy()
    say('Draft the reply to Toby')
    await wait(DICTATION_AUTO_SEND_MS + 100)
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(onSend.mock.calls[0][0]).toBe('Draft the reply to Toby')
    expect(mic.start).toHaveBeenCalledTimes(1)
    expect(mic.active).toBe(true)
    // The Listening state persists across takes.
    expect(mic.props!.keepListening).toBe(true)
    say('And cc Shiloh')
    await wait(DICTATION_AUTO_SEND_MS + 100)
    expect(onSend).toHaveBeenCalledTimes(2)
    expect(onSend.mock.calls[1][0]).toBe('And cc Shiloh')
    expect(mic.start).toHaveBeenCalledTimes(2)
  })

  it('never speaks or plays anything back in this mode', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    render(<Composer onSend={vi.fn()} />)
    userStart()
    say('One')
    await wait(DICTATION_AUTO_SEND_MS + 100)
    say('Two')
    await wait(DICTATION_AUTO_SEND_MS + 100)
    expect(mic.start).toHaveBeenCalledTimes(2)
    expect(speak).not.toHaveBeenCalled()
    // Nothing is READ back. The only sound is the short "sent" earcon after
    // each auto-send (Avery: every hands-off send chimes).
    expect(played.every(src => src.endsWith(SENT_SRC))).toBe(true)
    expect(tts.ttsSpeech).not.toHaveBeenCalled()
    expect(tts.ttsAudioUrl).not.toHaveBeenCalled()
  })

  it('keep-listening OFF (auto-send on): sends once, never re-arms', async () => {
    cacheDictationAutoSend(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    userStart()
    expect(mic.props!.keepListening).toBe(false)
    say('Draft it')
    await wait(DICTATION_AUTO_SEND_MS + 100)
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(mic.start).not.toHaveBeenCalled()
  })

  it('auto-send OFF (keep-listening stored on): inert, nothing sends or re-arms', async () => {
    cacheDictationKeepListening(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    userStart()
    expect(mic.props!.keepListening).toBe(false)
    say('Draft it')
    await userStop()
    await wait(DICTATION_AUTO_SEND_MS * 3)
    expect(onSend).not.toHaveBeenCalled()
    expect(mic.start).not.toHaveBeenCalled()
  })

  it('tapping Stop is final: its countdown still sends, then the mic stays off', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    userStart()
    say('Last thing')
    await userStop()
    expect(mic.props!.keepListening).toBe(false)
    await wait(DICTATION_AUTO_SEND_MS + 100)
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(onSend.mock.calls[0][0]).toBe('Last thing')
    await wait(DICTATION_AUTO_SEND_MS * 3)
    expect(mic.start).not.toHaveBeenCalled()
  })

  it('Stop on a re-armed take ends the loop too', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    userStart()
    say('First')
    await wait(DICTATION_AUTO_SEND_MS + 100)
    expect(mic.start).toHaveBeenCalledTimes(1)
    await userStop()
    await wait(DICTATION_AUTO_SEND_MS * 3)
    expect(mic.start).toHaveBeenCalledTimes(1)
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(screen.queryByTestId('keep-listening-hint')).toBeNull()
  })

  it('typing cancels the countdown and the loop', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    userStart()
    say('Draft the reply')
    await wait(1000)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Draft the reply to Toby' } })
    expect(mic.props!.keepListening).toBe(false)
    expect(screen.queryByTestId('autosend-ring')).toBeNull()
    await wait(DICTATION_AUTO_SEND_MS * 3)
    expect(onSend).not.toHaveBeenCalled()
    // Even if that take later auto-sends, nothing re-arms.
    say('please')
    await wait(DICTATION_AUTO_SEND_MS + 100)
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(mic.start).not.toHaveBeenCalled()
  })

  it('a tap in the composer ends the loop', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    userStart()
    fireEvent.pointerDown(screen.getByRole('textbox'))
    expect(mic.props!.keepListening).toBe(false)
    say('Hello')
    await wait(DICTATION_AUTO_SEND_MS + 100)
    expect(mic.start).not.toHaveBeenCalled()
  })

  it('an empty re-armed take never sends and keeps listening', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    userStart()
    say('First')
    await wait(DICTATION_AUTO_SEND_MS + 100)
    expect(onSend).toHaveBeenCalledTimes(1)
    // Silence, with only blank live guesses.
    act(() => mic.props!.onInterim!(''))
    act(() => mic.props!.onFinal!('   '))
    await wait(DICTATION_AUTO_SEND_MS * 5)
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(screen.queryByTestId('autosend-ring')).toBeNull()
    expect(mic.active).toBe(true)
    expect(mic.start).toHaveBeenCalledTimes(1)
    expect(mic.props!.keepListening).toBe(true)
  })

  it('unmount (leaving the thread) mid-send: no re-arm, the mic is released', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    let release!: () => void
    const onSend = vi.fn(() => new Promise<void>(r => { release = r }))
    // Hold the flush open so the unmount lands between send and re-arm.
    let finishFlush!: () => void
    mic.flush.mockImplementationOnce(() => new Promise<void>(r => { finishFlush = r }))
    const { unmount } = render(<Composer onSend={onSend} />)
    userStart()
    say('Bye')
    await wait(DICTATION_AUTO_SEND_MS + 100)
    expect(mic.flush).toHaveBeenCalledTimes(1)
    unmount()
    expect(mic.unmounted).toBe(1)
    expect(mic.active).toBe(false)
    await act(async () => { finishFlush(); release?.() })
    await wait(DICTATION_AUTO_SEND_MS * 2)
    expect(mic.start).not.toHaveBeenCalled()
  })

  it('switching threads stops the take (words kept, unsent) and ends the loop', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    const onSend = vi.fn()
    const { rerender } = render(<Composer onSend={onSend} persistKey="task-1" />)
    userStart()
    say('Half a thought')
    rerender(<Composer onSend={onSend} persistKey="task-2" />)
    await wait(0)
    expect(mic.flush).toHaveBeenCalledTimes(1)
    expect(mic.active).toBe(false)
    await wait(DICTATION_AUTO_SEND_MS * 3)
    expect(onSend).not.toHaveBeenCalled()
    expect(mic.start).not.toHaveBeenCalled()
  })

  it('the page hiding stops the take and the loop, without sending', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    userStart()
    say('Half a thought')
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' })
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
    expect(mic.flush).toHaveBeenCalledTimes(1)
    expect(mic.active).toBe(false)
    expect(mic.props!.keepListening).toBe(false)
    await wait(DICTATION_AUTO_SEND_MS * 3)
    expect(onSend).not.toHaveBeenCalled()
    expect(mic.start).not.toHaveBeenCalled()
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('Half a thought')
  })

  it('a mic that will not open ends the loop, no retry storm', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    const onSend = vi.fn()
    render(<Composer onSend={onSend} />)
    userStart()
    say('First')
    mic.startOk = false
    await wait(DICTATION_AUTO_SEND_MS + 100)
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(mic.start).toHaveBeenCalledTimes(1)
    expect(mic.props!.keepListening).toBe(false)
    await wait(DICTATION_AUTO_SEND_MS * 5)
    expect(mic.start).toHaveBeenCalledTimes(1)
  })

  it('turning a setting off while the send is in flight: no re-arm', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    const onSend = vi.fn()
    let finishFlush!: () => void
    mic.flush.mockImplementationOnce(() => new Promise<void>(r => {
      finishFlush = () => {
        mic.active = false
        mic.props!.onActiveChange?.(false)
        mic.props!.onTakeEnd?.()
        r()
      }
    }))
    render(<Composer onSend={onSend} />)
    userStart()
    say('Last one')
    await wait(DICTATION_AUTO_SEND_MS + 100)
    expect(mic.flush).toHaveBeenCalledTimes(1)
    act(() => cacheDictationKeepListening(false))
    await act(async () => { finishFlush() })
    await wait(DICTATION_AUTO_SEND_MS * 2)
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(mic.start).not.toHaveBeenCalled()
  })

  it('page hiding with a slow flush: late words never start a countdown', async () => {
    cacheDictationAutoSend(true)
    cacheDictationKeepListening(true)
    const onSend = vi.fn()
    let finishFlush!: () => void
    mic.flush.mockImplementationOnce(() => new Promise<void>(r => {
      // The last words land while the take is still finishing.
      mic.props!.onFinal!('and the rest')
      finishFlush = () => {
        mic.active = false
        mic.props!.onActiveChange?.(false)
        mic.props!.onTakeEnd?.()
        r()
      }
    }))
    render(<Composer onSend={onSend} />)
    userStart()
    say('Half a thought')
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' })
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
    await wait(DICTATION_AUTO_SEND_MS * 2)
    await act(async () => { finishFlush() })
    await wait(DICTATION_AUTO_SEND_MS * 3)
    expect(onSend).not.toHaveBeenCalled()
    expect(screen.queryByTestId('autosend-ring')).toBeNull()
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('Half a thought and the rest')
  })

  it('applies only with both settings on and never in hands-free', () => {
    const base = { autoSend: true, keepListening: true, handsFree: false }
    expect(keepListeningApplies(base)).toBe(true)
    expect(keepListeningApplies({ ...base, autoSend: false })).toBe(false)
    expect(keepListeningApplies({ ...base, keepListening: false })).toBe(false)
    expect(keepListeningApplies({ ...base, handsFree: true })).toBe(false)
  })
})
