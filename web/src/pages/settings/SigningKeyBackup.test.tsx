/* Settings > Releases > Signing key: the page says why "Download backup" is off. */
import { expect, it, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

vi.mock('../../lib/api', async (orig) => ({
  ...(await orig<typeof import('../../lib/api')>()),
  downloadNeoKeyBackup: vi.fn(),
  getMe: vi.fn(async () => ({ role: 'super_admin', email: 'a@example.org' })),
  getNeoReleases: vi.fn(async () => ({
    gates: { publisher_enabled: true, signing_key_present: true, signing_key_label: 'k', ready: true },
    channels: { beta: null, stable: null }, history: { beta: [], stable: [] }, artifacts: [],
    bootstrap: { present: false }, jobs: [],
  })),
  getNeoSigningKey: vi.fn(async () => ({
    key: {
      vault_provisioned: true, label: 'k', error: null, next: null, retired: [],
      active: { fingerprint: 'ed25519:test', public_key: 'PUB', status: 'active', created_at: 1, created_by: null },
    },
    audit: [],
  })),
}))

import { ApiError, downloadNeoKeyBackup } from '../../lib/api'
import { NeoReleasesPane } from './NeoUpdatesPane'

it('says what the backup passphrase still needs, and turns the button on when nothing is missing', async () => {
  render(<MemoryRouter><NeoReleasesPane /></MemoryRouter>)
  const first = await screen.findByPlaceholderText('passphrase')
  const second = screen.getByPlaceholderText('repeat passphrase')
  const button = screen.getByText('Download backup', { selector: 'button' }) as HTMLButtonElement
  const type = (a: string, b: string) => {
    fireEvent.change(first, { target: { value: a } })
    fireEvent.change(second, { target: { value: b } })
  }
  const hint = document.getElementById('key-backup-hint')!
  expect(hint.getAttribute('role')).toBe('status') // read out as it changes
  expect(first.getAttribute('aria-describedby')).toBe('key-backup-hint')
  expect(second.getAttribute('aria-describedby')).toBe('key-backup-hint')

  for (const [a, b, text, on] of [
    ['', '', '12 more characters needed', false],
    ['abcdefghi', 'abcdefghi', '3 more characters needed', false],
    ['abcdefghijk', '', '1 more character needed', false],
    ['😀😀😀😀😀😀', '😀😀😀😀😀😀', '6 more characters needed', false], // as the server counts
    ['abcdefghijkl', '', 'Type the same passphrase in the second box', false],
    ['abcdefghijkl', 'abcdefghijkX', 'The two do not match', false],
    ['abcdefghijkl', 'abcdefghijkl', 'Ready to download', true],
  ] as const) {
    type(a, b)
    expect(hint.textContent).toBe(text)
    expect(button.disabled).toBe(!on)
  }
  // A failure is said next to the button, and read out.
  const why = 'The activity log on this server cannot be written, so no backup was made'
  vi.mocked(downloadNeoKeyBackup).mockRejectedValue(new ApiError(409, why, undefined, 'refused'))
  fireEvent.click(button)
  const alert = await screen.findByText(why)
  expect(alert.getAttribute('role')).toBe('alert')
  expect(hint.nextElementSibling).toBe(alert)
})
