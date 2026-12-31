import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { CopyTaskLinkButton, taskLink } from './CopyTaskLinkButton'

describe('CopyTaskLinkButton', () => {
  it('copies the absolute task URL and shows a success toast', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })
    render(<CopyTaskLinkButton taskNumber={4012} />)
    fireEvent.click(screen.getByRole('button', { name: 'Copy link to this thread' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(taskLink(4012)))
    expect(taskLink(4012)).toBe(`${window.location.origin}${import.meta.env.BASE_URL}tasks/4012`)
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('Link copied'))
  })

  it('shows an error toast when the clipboard is denied', async () => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockRejectedValue(new Error('denied')) } })
    render(<CopyTaskLinkButton taskNumber={7} />)
    fireEvent.click(screen.getByRole('button', { name: 'Copy link to this thread' }))
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain("Couldn't copy"))
  })
})
