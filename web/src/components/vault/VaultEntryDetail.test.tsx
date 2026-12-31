import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { VaultEntryDetail } from './VaultEntryDetail'
import type { VaultEntry } from '../../lib/api'

vi.mock('../../hooks/useVaultOtp', () => ({
  useVaultOtp: () => ({ code: '123456', period: 30, left: 12, error: null }),
}))

const stored: VaultEntry = {
  id: '7', label: 'Acme', kind: 'login', url: 'https://acme.io', urls: ['https://login.acme.io'],
  username: 'owner', has_password: true, has_totp: true, has_note: true,
}

describe('vault entry detail', () => {
  it('existing: every field, secrets masked until the eye, reveal is lazy', async () => {
    const loadStored = vi.fn().mockResolvedValue({ ...stored, password: 'pw-STORED', totp_secret: 'JBSWY3DP', note: 'n1' })
    render(<VaultEntryDetail mode="existing" entry={stored} loadStored={loadStored} onSaveField={vi.fn()} onClose={() => {}} />)
    expect(screen.getByTestId('detail-value-label').textContent).toBe('Acme')
    expect(screen.getByTestId('detail-value-username').textContent).toBe('owner')
    expect(screen.getByTestId('detail-value-password').textContent).toBe('••••••••••')
    expect(screen.getByTestId('detail-sites').textContent).toBe('acme.io, login.acme.io')
    expect(screen.getByTestId('detail-otp').textContent).toMatch(/123 456/)
    expect(loadStored).not.toHaveBeenCalled()
    expect(document.body.textContent).not.toContain('pw-STORED')
    fireEvent.click(screen.getByLabelText('Show password'))
    await waitFor(() => expect(screen.getByTestId('detail-value-password').textContent).toBe('pw-STORED'))
    expect(loadStored).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByLabelText('Hide password'))
    expect(screen.getByTestId('detail-value-password').textContent).toBe('••••••••••')
  })

  it('existing + shared: "Shared by", no pencils, eye and copy still reveal', async () => {
    const shared: VaultEntry = { ...stored, shared: true, shared_by: 'avery@org7.example' }
    const loadStored = vi.fn().mockResolvedValue({ ...shared, password: 'pw-SHARED' })
    render(<VaultEntryDetail mode="existing" entry={shared} loadStored={loadStored} onSaveField={vi.fn()} onClose={() => {}} />)
    expect(screen.getByTestId('detail-shared-by').textContent).toContain('avery@org7.example')
    expect(screen.queryByLabelText('Edit username')).toBeNull()
    expect(screen.queryByLabelText('Edit password')).toBeNull()
    expect(screen.getByLabelText('Copy password')).toBeTruthy()
    fireEvent.click(screen.getByLabelText('Show password'))
    await waitFor(() => expect(screen.getByTestId('detail-value-password').textContent).toBe('pw-SHARED'))
  })

  it('existing: the pencil edits one field in place and saves just that field', async () => {
    const onSaveField = vi.fn().mockResolvedValue(undefined)
    render(<VaultEntryDetail mode="existing" entry={stored} loadStored={vi.fn()} onSaveField={onSaveField} onClose={() => {}} />)
    fireEvent.click(screen.getByLabelText('Edit username'))
    fireEvent.change(screen.getByLabelText('Edit Username'), { target: { value: 'owner2' } })
    fireEvent.click(screen.getByLabelText('Save Username'))
    await waitFor(() => expect(onSaveField).toHaveBeenCalledWith({ username: 'owner2' }))
  })

  it('existing: emptying a secret clears it (explicit null)', async () => {
    const onSaveField = vi.fn().mockResolvedValue(undefined)
    const loadStored = vi.fn().mockResolvedValue({ ...stored, password: 'pw-STORED' })
    render(<VaultEntryDetail mode="existing" entry={stored} loadStored={loadStored} onSaveField={onSaveField} onClose={() => {}} />)
    fireEvent.click(screen.getByLabelText('Edit password'))
    await waitFor(() => expect((screen.getByLabelText('Edit Password') as HTMLInputElement).value).toBe('pw-STORED'))
    fireEvent.change(screen.getByLabelText('Edit Password'), { target: { value: '' } })
    fireEvent.click(screen.getByLabelText('Save Password'))
    await waitFor(() => expect(onSaveField).toHaveBeenCalledWith({ password: null }))
  })

  it('new: prefilled from the capture, password fetched only on the eye, Create sends edits', async () => {
    const loadProposed = vi.fn().mockResolvedValue({ password: 'pw-TYPED' })
    const onCommit = vi.fn()
    render(
      <VaultEntryDetail mode="new" proposed={{ host: 'app.acme.io', username: 'owner', hasPassword: true }}
        loadProposed={loadProposed} onCommit={onCommit} onClose={() => {}} />,
    )
    expect(screen.getByText('New login for app.acme.io')).toBeTruthy()
    expect(screen.getByTestId('detail-value-label').textContent).toBe('app.acme.io')
    expect(screen.getByTestId('detail-value-url').textContent).toBe('https://app.acme.io')
    expect(screen.getByTestId('detail-value-password').textContent).toBe('••••••••••')
    expect(loadProposed).not.toHaveBeenCalled()
    fireEvent.click(screen.getByLabelText('Show password'))
    await waitFor(() => expect(screen.getByTestId('detail-value-password').textContent).toBe('pw-TYPED'))
    fireEvent.click(screen.getByLabelText('Edit name'))
    fireEvent.change(screen.getByLabelText('Edit Name'), { target: { value: 'Acme work' } })
    fireEvent.click(screen.getByLabelText('Save Name'))
    await waitFor(() => expect(screen.getByTestId('detail-value-label').textContent).toBe('Acme work'))
    fireEvent.click(screen.getByText('Create'))
    expect(onCommit).toHaveBeenCalledWith({ label: 'Acme work' })
  })

  it('update: shows what changes, current and new password each behind its own eye', async () => {
    const loadStored = vi.fn().mockResolvedValue({ ...stored, password: 'pw-OLD' })
    const loadProposed = vi.fn().mockResolvedValue({ password: 'pw-NEW' })
    const onCommit = vi.fn()
    render(
      <VaultEntryDetail mode="update" entry={stored}
        proposed={{ host: 'portal.acme.io', username: 'owner', hasPassword: true }}
        loadStored={loadStored} loadProposed={loadProposed} onCommit={onCommit} onClose={() => {}} />,
    )
    expect(screen.getByText('Update Acme')).toBeTruthy()
    expect(screen.getByTestId('detail-before-password').textContent).toBe('••••••••••')
    expect(screen.getByTestId('detail-sites').textContent).toContain('portal.acme.io (adds)')
    // username unchanged: no "now" row for it
    expect(screen.queryByTestId('detail-before-username')).toBeNull()
    fireEvent.click(screen.getByLabelText('Show current password'))
    await waitFor(() => expect(screen.getByTestId('detail-before-password').textContent).toBe('pw-OLD'))
    expect(loadProposed).not.toHaveBeenCalled()
    fireEvent.click(screen.getByLabelText('Show password'))
    await waitFor(() => expect(screen.getByTestId('detail-value-password').textContent).toBe('pw-NEW'))
    fireEvent.click(screen.getByText('Update existing'))
    expect(onCommit).toHaveBeenCalledWith({})
  })

  it('update: a different username is shown as a change', () => {
    render(
      <VaultEntryDetail mode="update" entry={stored} proposed={{ host: 'acme.io', username: 'someone', hasPassword: true }}
        loadStored={vi.fn()} loadProposed={vi.fn()} onCommit={vi.fn()} onClose={() => {}} />,
    )
    expect(screen.getByTestId('detail-before-username').textContent).toBe('owner')
    expect(screen.getByTestId('detail-value-username').textContent).toBe('someone')
  })

  it('existing: copy password without the eye, reveals once, never shows it', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    const loadStored = vi.fn().mockResolvedValue({ ...stored, password: 'pw-STORED' })
    render(<VaultEntryDetail mode="existing" entry={stored} loadStored={loadStored} onSaveField={vi.fn()} onClose={() => {}} />)
    fireEvent.click(screen.getByLabelText('Copy password'))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('pw-STORED'))
    expect(loadStored).toHaveBeenCalledTimes(1)
    expect(screen.getByTestId('detail-value-password').textContent).toBe('••••••••••')
    fireEvent.click(screen.getByLabelText('Copy username'))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('owner'))
    fireEvent.click(screen.getByLabelText('Copy current code'))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('123456'))
  })

  it('copy uses a promise ClipboardItem when available (Safari keeps the tap)', async () => {
    const write = vi.fn().mockResolvedValue(undefined)
    const writeText = vi.fn()
    Object.defineProperty(navigator, 'clipboard', { value: { write, writeText }, configurable: true })
    class FakeItem { items: Record<string, Promise<Blob>>; constructor(items: Record<string, Promise<Blob>>) { this.items = items } }
    vi.stubGlobal('ClipboardItem', FakeItem)
    const loadStored = vi.fn().mockResolvedValue({ ...stored, password: 'pw-STORED' })
    render(<VaultEntryDetail mode="existing" entry={stored} loadStored={loadStored} onSaveField={vi.fn()} onClose={() => {}} />)
    fireEvent.click(screen.getByLabelText('Copy password'))
    await waitFor(() => expect(write).toHaveBeenCalledTimes(1))
    const item = write.mock.calls[0][0][0] as FakeItem
    const blob = await item.items['text/plain']
    expect(await blob.text()).toBe('pw-STORED')
    expect(writeText).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })
})
