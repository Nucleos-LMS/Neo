import { afterEach, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'

vi.mock('../lib/api', () => ({
  searchContacts: vi.fn(async () => ({ contacts: [{ name: 'Toby Example', email: 'toby@example.com' }] })),
}))

import { ContactPillInput } from './ContactPillInput'

afterEach(() => vi.useRealTimers())

// On iPad: inside the task header's "+N" participants panel — an
// overflow-hidden HeaderPopover — the results list was an absolute child and
// got clipped, so typing a name showed no dropdown. The list must render
// OUTSIDE any clipping ancestor (portalled to <body>).
it('renders search results outside an overflow-hidden ancestor', async () => {
  vi.useFakeTimers()
  const onChange = vi.fn()
  render(
    <div data-testid="clip" style={{ overflow: 'hidden' }}>
      <ContactPillInput value={[]} onChange={onChange} ariaLabel="Add participant" />
    </div>,
  )
  fireEvent.change(screen.getByLabelText('Add participant'), { target: { value: 'Toby' } })
  await act(async () => { await vi.advanceTimersByTimeAsync(500) })
  const list = screen.getByRole('listbox')
  expect(screen.getByTestId('clip').contains(list)).toBe(false)
  expect(list.parentElement).toBe(document.body)
  // Picking an option still reaches onChange through the portal.
  fireEvent.mouseDown(screen.getByRole('option'))
  expect(onChange).toHaveBeenCalledWith(['toby@example.com'])
})
