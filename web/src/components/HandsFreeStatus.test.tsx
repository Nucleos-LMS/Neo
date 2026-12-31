import { describe, expect, it, afterEach, vi } from 'vitest'
import { render, cleanup, fireEvent } from '@testing-library/react'
import { HandsFreeStatus, RecordingNotice, RecordingNoticeWithoutChat } from './HandsFreeToggle'
import { HandsFreeContext, type HandsFree } from '../lib/handsFree'
import type { MicStatus } from '../lib/micState'

afterEach(cleanup)

function hf(micStatus: MicStatus | null, resume = vi.fn()): HandsFree {
  return { state: 'listening', buffer: '', mic: true, micStatus, resume } as unknown as HandsFree
}

describe('HandsFreeStatus (mic self-heal labels in the composer hint row)', () => {
  it('a broken mic that is healing reads "Reconnecting mic…" and is not a button', () => {
    const r = render(<HandsFreeStatus hf={hf({ live: false, reason: 'ended', healing: true })} />)
    expect(r.container.textContent).toContain('Reconnecting mic…')
    expect(r.queryByTestId('handsfree-resume')).toBeNull()
  })

  it('only a browser that needs a gesture makes the line a resume button', () => {
    const resume = vi.fn()
    const r = render(<HandsFreeStatus hf={hf({ live: false, reason: 'asleep', needsTap: true }, resume)} />)
    expect(r.container.textContent).toContain('Tap anywhere to resume the mic')
    fireEvent.click(r.getByTestId('handsfree-resume'))
    expect(resume).toHaveBeenCalledTimes(1)
  })

  it('"Mic paused" for the record button is a plain label: a tap must not steal the mic back', () => {
    const r = render(<HandsFreeStatus hf={hf({ live: false, reason: 'recorder' })} />)
    expect(r.container.textContent).toContain('Mic paused')
    expect(r.container.textContent).toContain('The record button has the mic')
    expect(r.queryByTestId('handsfree-resume')).toBeNull()
    expect(r.getByTestId('handsfree-paused')).toBeTruthy()
  })

  it('"connecting" never shows a reason line', () => {
    const r = render(<HandsFreeStatus hf={hf({ live: false, reason: 'connecting', needsTap: true })} />)
    expect(r.container.textContent).not.toContain('— Opening the mic')
  })
})

describe('RecordingNotice (session recorder)', () => {
  it('says who, what and how long at first; closed, the red line stays', () => {
    const r = render(<RecordingNotice />)
    const box = r.getByTestId('handsfree-recording')
    expect(box.textContent).toMatch(/You are being recorded/)
    expect(box.textContent).toMatch(/administrator of this Neo turned recording on/)
    expect(box.textContent).toMatch(/14 days/)
    fireEvent.click(r.getByRole('button', { name: 'Got it' }))
    expect(box.textContent).toMatch(/You are being recorded/)
    expect(box.textContent).not.toMatch(/14 days/)
    cleanup()                       // the next thread: not explained again
    const again = render(<RecordingNotice />)
    fireEvent.click(again.getByRole('button', { name: 'What is recorded?' }))
    expect(again.container.textContent).toMatch(/what your microphone hears/)
  })

  it('stays on a page that hides the message box, only while recording', () => {
    const page = (over: Partial<HandsFree>) => (
      <HandsFreeContext.Provider value={{ ...hf(null), active: true, recording: true, ...over } as HandsFree}>
        <RecordingNoticeWithoutChat />
      </HandsFreeContext.Provider>
    )
    const r = render(page({}))
    expect(r.getByTestId('handsfree-recording').textContent).toMatch(/You are being recorded/)
    r.rerender(page({ recording: false }))
    expect(r.queryByTestId('handsfree-recording')).toBeNull()
    r.rerender(page({ active: false }))
    expect(r.queryByTestId('handsfree-recording')).toBeNull()
  })
})
