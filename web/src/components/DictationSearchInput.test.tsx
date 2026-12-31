/* The task-search mic: the composer's MicButton, compact, in the
 * box. Words land in the box as they're recognised; the live guess and the
 * processing status show; nothing is ever submitted. */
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

import { DictationSearchInput } from './DictationSearchInput'

function Harness({ onSubmit }: { onSubmit: () => void }) {
  const [q, setQ] = useState('')
  return (
    <form onSubmit={e => { e.preventDefault(); onSubmit() }}>
      <DictationSearchInput value={q} onChange={setQ} placeholder="Search tasks by meaning…" />
    </form>
  )
}

afterEach(() => { mic.props = null })

describe('DictationSearchInput', () => {
  it('renders a mic inside the box, compact and deferring to hands-free', () => {
    render(<Harness onSubmit={() => {}} />)
    expect(screen.getByRole('button', { name: 'Search by voice' })).toBeTruthy()
    expect(mic.props!.compact).toBe(true)
    expect(mic.props!.deferToHandsFree).toBe(true)
  })

  it('streams words into the box without submitting', () => {
    const onSubmit = vi.fn()
    render(<Harness onSubmit={onSubmit} />)
    const box = screen.getByRole('searchbox', { name: 'Search tasks' }) as HTMLInputElement
    act(() => mic.props!.onStateChange!('recording'))
    // Recording, nothing heard yet: the status shows.
    expect(screen.getByTestId('search-live-ghost').textContent).toContain('Listening…')
    act(() => mic.props!.onInterim!('quarterly'))
    expect(box.value).toBe('')
    expect(screen.getByTestId('search-live-ghost').textContent).toContain('quarterly')
    act(() => { mic.props!.onInterim!(''); mic.props!.onFinal!('quarterly plan') })
    expect(box.value).toBe('quarterly plan')
    act(() => mic.props!.onFinal!('for Acme'))
    expect(box.value).toBe('quarterly plan for Acme')
    act(() => mic.props!.onStateChange!('transcribing'))
    expect(screen.getByTestId('search-live-ghost').textContent).toContain('Transcribing…')
    act(() => mic.props!.onStateChange!('idle'))
    expect(screen.queryByTestId('search-live-ghost')).toBeNull()
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('a clip transcript replaces the streamed words; a cancel takes them back', () => {
    render(<Harness onSubmit={() => {}} />)
    const box = screen.getByRole('searchbox', { name: 'Search tasks' }) as HTMLInputElement
    fireEvent.change(box, { target: { value: 'invoice' } })
    act(() => mic.props!.onFinal!('from acme'))
    act(() => mic.props!.onTranscript('from Acme Corp', 'from acme'))
    expect(box.value).toBe('invoice from Acme Corp')
    act(() => mic.props!.onFinal!('oops'))
    act(() => mic.props!.onDiscardLive!('oops'))
    expect(box.value).toBe('invoice from Acme Corp')
  })
})
