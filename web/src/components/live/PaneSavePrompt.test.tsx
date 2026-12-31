import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { AddAuthenticator, PaneSavePrompt, offerText, savedText } from './PaneSavePrompt'

describe('save-to-vault prompt', () => {
  const offer = { id: 'o1', action: 'save' as const, host: 'acme.io', username: 'owner', label: 'acme.io' }

  it('words save / update / new password / key', () => {
    expect(offerText(offer)).toBe('Save this login for owner on acme.io to the vault?')
    expect(offerText({ ...offer, new_password: true })).toMatch(/new password/)
    expect(offerText({ ...offer, action: 'update', label: 'Acme' })).toMatch(/^Update the saved password for owner on Acme/)
    expect(offerText({ ...offer, action: 'totp', label: 'Acme' })).toMatch(/authenticator key for Acme/)
  })

  // Neo's own passkey, offered after a registration in the pane.
  it('words a passkey offer and save, with no Details view', () => {
    const pk = { ...offer, action: 'passkey' as const, host: 'login.microsoft.com', label: 'Neo passkey - login.microsoft.com' }
    expect(offerText(pk)).toBe("Save Neo's new passkey for owner on login.microsoft.com to the vault?")
    expect(savedText({ ok: true, action: 'passkey', choice: 'save', label: 'Neo passkey - login.microsoft.com', host: 'login.microsoft.com' }))
      .toBe("Saved Neo's passkey as Neo passkey - login.microsoft.com. Neo can sign in with it on login.microsoft.com.")
    render(<PaneSavePrompt offer={pk} saved={null} onReply={() => {}} onUndo={() => {}} onDone={() => {}} onDetails={() => {}} />)
    expect(screen.queryByText('Details')).toBeNull()
    expect(screen.getByText('Save')).toBeTruthy()
  })

  it('Save / Never / Not now answer with the offer id', () => {
    const onReply = vi.fn()
    for (const [label, choice] of [['Save', 'save'], ['Never for this site', 'never'], ['Not now', 'dismiss']]) {
      const { unmount } = render(<PaneSavePrompt offer={offer} saved={null} onReply={onReply} onUndo={() => {}} onDone={() => {}} />)
      fireEvent.click(screen.getByText(label))
      expect(onReply).toHaveBeenLastCalledWith('o1', choice)
      unmount()
    }
    expect(onReply).toHaveBeenCalledTimes(3)
  })

  // A second tap while the first was in flight sent a
  // second cred_reply, which came back "expired" over the saved message.
  it('a double tap on Save sends one reply and shows Saving…', () => {
    const onReply = vi.fn()
    render(<PaneSavePrompt offer={offer} saved={null} onReply={onReply} onUndo={() => {}} onDone={() => {}} />)
    fireEvent.click(screen.getByText('Save'))
    fireEvent.click(screen.getByText('Saving…'))
    fireEvent.click(screen.getByText('Never for this site'))
    expect(onReply.mock.calls).toEqual([['o1', 'save']])
  })

  it('Details opens the entry and keeps Save / Never / Not now as they were', () => {
    const onDetails = vi.fn()
    const onReply = vi.fn()
    const upd = { ...offer, action: 'update' as const, entry_id: '7' }
    const { rerender } = render(
      <PaneSavePrompt offer={upd} saved={null} onReply={onReply} onUndo={() => {}} onDone={() => {}} onDetails={onDetails} />,
    )
    fireEvent.click(screen.getByText('Details'))
    expect(onDetails).toHaveBeenCalledWith(upd)
    rerender(<PaneSavePrompt offer={upd} saved={null} onReply={onReply} onUndo={() => {}} onDone={() => {}} onDetails={onDetails} detailsOpen />)
    expect(screen.getByTestId('cred-details').textContent).toBe('Hide details')
    fireEvent.click(screen.getByText('Update'))
    expect(onReply).toHaveBeenCalledWith('o1', 'save')
  })

  it('no Details on an authenticator-key offer', () => {
    render(<PaneSavePrompt offer={{ ...offer, action: 'totp' }} saved={null} onReply={() => {}} onUndo={() => {}} onDone={() => {}} onDetails={() => {}} />)
    expect(screen.queryByTestId('cred-details')).toBeNull()
  })

  it('an auto-saved key shows Undo and says the code was typed', () => {
    const onUndo = vi.fn()
    const saved = { id: 'k1', ok: true, action: 'totp', choice: 'save', label: 'Acme', auto: true, filled_code: true, undo: true }
    expect(savedText(saved)).toBe('Authenticator detected. Saved the key to Acme and typed the first code. Tap Verify on the page.')
    render(<PaneSavePrompt offer={null} saved={saved} onReply={() => {}} onUndo={onUndo} onDone={() => {}} />)
    fireEvent.click(screen.getByText('Undo'))
    expect(onUndo).toHaveBeenCalledWith('k1')
  })

  it('dismiss renders nothing; errors are specific', () => {
    const { container } = render(
      <PaneSavePrompt offer={null} saved={{ ok: true, choice: 'dismiss' }} onReply={() => {}} onUndo={() => {}} onDone={() => {}} />,
    )
    expect(container.textContent).toBe('')
    expect(savedText({ ok: false, error: 'vault_not_set_up' })).toMatch(/not set up/)
    expect(savedText({ ok: false, error: 'bad_key' })).toMatch(/setup key/)
  })

  it('Add authenticator sends the pasted key', () => {
    const onAdd = vi.fn()
    render(<AddAuthenticator host="acme.io" onAdd={onAdd} />)
    fireEvent.click(screen.getByText('Add authenticator for acme.io'))
    fireEvent.change(screen.getByLabelText('Authenticator setup key'), { target: { value: 'JBSW Y3DP EHPK 3PXP' } })
    fireEvent.click(screen.getByText('Save key'))
    expect(onAdd).toHaveBeenCalledWith('JBSW Y3DP EHPK 3PXP')
  })

  it('says a login is already saved instead of offering it again', () => {
    expect(savedText({ ok: true, action: 'saved', already: true, label: 'Acme', host: 'acme.test' }))
      .toBe('Already saved in your vault as Acme.')
    expect(savedText({ ok: true, action: 'totp', already: true })).toBe('That authenticator is already in the vault.')
  })
})
