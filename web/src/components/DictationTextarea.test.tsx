/* The shared mic text box: the composer's MicButton in its full
 * form, words streaming into the box, status shown, never submitting. */
import { act, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { RecorderState } from '../hooks/useAudioRecorder'

type MicProps = {
  onFinal?: (t: string) => void
  onInterim?: (t: string) => void
  onTranscript: (t: string, live?: string) => void
  onDiscardLive?: (t: string) => void
  onStateChange?: (s: RecorderState) => void
  onActiveChange?: (a: boolean) => void
  compact?: boolean
  deferToHandsFree?: boolean
  label?: string
}
const mic: { props: MicProps | null } = { props: null }
vi.mock('./MicButton', () => ({
  MicButton: function MicStub(props: MicProps) {
    mic.props = props
    return <button type="button" aria-label={props.label} />
  },
}))

import { DictationTextarea } from './DictationTextarea'

function Harness({ onSubmit }: { onSubmit: () => void }) {
  const [v, setV] = useState('')
  return (
    <form onSubmit={e => { e.preventDefault(); onSubmit() }}>
      <DictationTextarea aria-label="Note" value={v} onChange={setV} micLabel="Dictate note" placeholder="Type…" />
    </form>
  )
}

afterEach(() => { mic.props = null })

describe('DictationTextarea', () => {
  it('has the full composer mic (tray, not compact), deferring to hands-free', () => {
    render(<Harness onSubmit={() => {}} />)
    expect(screen.getByRole('button', { name: 'Dictate note' })).toBeTruthy()
    expect(mic.props!.compact).toBeFalsy()
    expect(mic.props!.deferToHandsFree).toBe(true)
  })

  it('streams words in, shows status, never submits', () => {
    const onSubmit = vi.fn()
    render(<Harness onSubmit={onSubmit} />)
    const box = screen.getByRole('textbox', { name: 'Note' }) as HTMLTextAreaElement
    fireEvent.change(box, { target: { value: 'Skip' } })
    act(() => mic.props!.onStateChange!('recording'))
    expect(screen.getByTestId('dictation-status').textContent).toContain('Listening…')
    act(() => mic.props!.onInterim!('the pitch'))
    expect(box.value).toBe('Skip')
    expect(screen.getByTestId('dictation-live-ghost').textContent).toContain('the pitch')
    act(() => { mic.props!.onInterim!(''); mic.props!.onFinal!('the pitch draft') })
    expect(box.value).toBe('Skip the pitch draft')
    act(() => mic.props!.onStateChange!('transcribing'))
    expect(screen.getByTestId('dictation-status').textContent).toContain('Transcribing…')
    act(() => mic.props!.onTranscript('the pitch drafts', 'the pitch draft'))
    expect(box.value).toBe('Skip the pitch drafts')
    act(() => mic.props!.onStateChange!('idle'))
    expect(screen.queryByTestId('dictation-status')).toBeNull()
    expect(onSubmit).not.toHaveBeenCalled()
  })
})
