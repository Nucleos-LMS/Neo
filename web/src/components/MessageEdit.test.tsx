import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { UserMessage } from './MessageBubble'
import type { Person } from '../lib/people'

// Edit an earlier message of your own, anywhere in the thread.

const me: Person = { id: 'owner', name: 'Avery', email: 'avery@org7.example', initials: 'AV', color: 'green' }

function renderMsg(props: Partial<React.ComponentProps<typeof UserMessage>> = {}) {
  return render(
    <MemoryRouter>
      <UserMessage person={me} time="2:56 PM" messageId="42" {...props}>
        {props.editText ?? 'Meet at teh cafe'}
      </UserMessage>
    </MemoryRouter>,
  )
}

describe('editing a sent message', () => {
  it('shows no pencil when the bubble is not editable (someone else / read-only)', () => {
    renderMsg({ editText: 'Meet at teh cafe' })
    expect(screen.queryByRole('button', { name: 'Edit message' })).toBeNull()
  })

  it('opens an inline editor seeded with the text, saves the new text', async () => {
    const onEdit = vi.fn().mockResolvedValue(undefined)
    renderMsg({ editText: 'Meet at teh cafe', onEdit })
    fireEvent.click(screen.getByRole('button', { name: 'Edit message' }))
    const box = screen.getByRole('textbox', { name: 'Edit your message' }) as HTMLTextAreaElement
    expect(box.value).toBe('Meet at teh cafe')
    fireEvent.change(box, { target: { value: 'Meet at the cafe' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(onEdit).toHaveBeenCalledWith('Meet at the cafe'))
    await waitFor(() => expect(screen.queryByTestId('message-editor')).toBeNull())
  })

  it('Cancel and Escape close the editor without saving', () => {
    const onEdit = vi.fn().mockResolvedValue(undefined)
    renderMsg({ editText: 'hello', onEdit })
    fireEvent.click(screen.getByRole('button', { name: 'Edit message' }))
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByTestId('message-editor')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Edit message' }))
    fireEvent.keyDown(screen.getByRole('textbox', { name: 'Edit your message' }), { key: 'Escape' })
    expect(screen.queryByTestId('message-editor')).toBeNull()
    expect(onEdit).not.toHaveBeenCalled()
  })

  it('a failed save keeps the editor open with the error', async () => {
    const onEdit = vi.fn().mockRejectedValue(new Error('Only the author can edit this message.'))
    renderMsg({ editText: 'hello', onEdit })
    fireEvent.click(screen.getByRole('button', { name: 'Edit message' }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Edit your message' }), { target: { value: 'hello there' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Only the author')
    expect(screen.getByTestId('message-editor')).toBeInTheDocument()
  })

  it('"edited" marker toggles the previous versions, newest first', () => {
    renderMsg({
      editText: 'Meet at 4pm',
      editedAt: 1796425000,
      edits: [
        { body: 'Meet at 2pm', edited_at: 1796424970 },
        { body: 'Meet at 3pm', edited_at: 1796425000 },
      ],
    })
    expect(screen.queryByTestId('edit-history')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'edited' }))
    const hist = screen.getByTestId('edit-history')
    expect(hist).toHaveTextContent('Previous versions (2)')
    const items = hist.querySelectorAll('li')
    expect(items[0]).toHaveTextContent('Meet at 3pm')
    expect(items[1]).toHaveTextContent('Meet at 2pm')
    fireEvent.click(screen.getByRole('button', { name: 'edited' }))
    expect(screen.queryByTestId('edit-history')).toBeNull()
  })

  it('an unedited message shows no marker', () => {
    renderMsg({ editText: 'hi', onEdit: vi.fn() })
    expect(screen.queryByRole('button', { name: 'edited' })).toBeNull()
  })
})
