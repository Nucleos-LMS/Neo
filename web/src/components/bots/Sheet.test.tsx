/* Regression: typing in a field inside a bot Sheet must
 * keep focus there. The sheet used to re-focus its close button on every
 * render (an inline onClose re-ran the effect), which on iOS hid the
 * keyboard after every keystroke. */
import { fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { describe, expect, it, vi } from 'vitest'
import { Sheet } from './Sheet'

function Harness({ onClose }: { onClose: () => void }) {
  const [v, setV] = useState('')
  return (
    <Sheet title="Ask for changes" onClose={() => onClose()}>
      <textarea aria-label="note" value={v} onChange={e => setV(e.target.value)} />
    </Sheet>
  )
}

describe('Sheet', () => {
  it('focuses close once on open, then leaves focus in the field while typing', () => {
    const onClose = vi.fn()
    render(<Harness onClose={onClose} />)
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Close' }))
    const ta = screen.getByRole('textbox', { name: 'note' })
    ta.focus()
    fireEvent.change(ta, { target: { value: 'a' } })
    fireEvent.change(ta, { target: { value: 'ab' } })
    expect(document.activeElement).toBe(ta)
    expect((ta as HTMLTextAreaElement).value).toBe('ab')
  })

  it('Escape and the close button still call the latest onClose', () => {
    const onClose = vi.fn()
    render(<Harness onClose={onClose} />)
    fireEvent.keyDown(window, { key: 'Escape' })
    fireEvent.click(screen.getByRole('button', { name: 'Close' }))
    expect(onClose).toHaveBeenCalledTimes(2)
  })
})
