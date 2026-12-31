/* A "Signed in only" Google row (openid/email/profile, no refresh token)
 * reads "Can read mail: no" in the same words as the connected rows, keeps
 * its Connect Gmail action, and shows no health/expiry. */
import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import type { IntegrationRow } from '../lib/api'
import { ConnectionPanel } from './ConnectionPanel'

const signedInOnly = {
  slug: 'google_primary',
  display_name: 'Google',
  kind: 'oauth',
  status: 'disconnected',
  actions: [],
  expires_at: null,
  signed_in_only: true,
  connection: {
    account: 'member@example.com',
    refresh_health: null,
    signed_in_only: true,
    can_read_mail: false,
    granted_scopes: ['openid', 'email', 'profile'],
    required_scopes: [],
    missing_scopes: [],
    accounts: [],
    actions: { connect_gmail: '/auth/google/connect/google_personal?product=gmail' },
  },
} as unknown as IntegrationRow

describe('ConnectionPanel signed-in-only Google row', () => {
  it('says "Can read mail: no" and keeps Connect Gmail', () => {
    render(<ConnectionPanel row={signedInOnly} onDisconnect={() => {}} />)
    expect(screen.getByText('Signed in only')).toBeTruthy()
    expect(screen.getByText('Can read mail: no')).toBeTruthy()
    const link = screen.getByRole('link', { name: 'Connect Gmail' })
    expect(link.getAttribute('href')).toContain('/auth/google/connect/google_personal')
  })

  it('shows no refresh health or expiry', () => {
    const { container } = render(<ConnectionPanel row={signedInOnly} onDisconnect={() => {}} />)
    const text = container.textContent || ''
    expect(text).not.toMatch(/Expire[sd]/)
    expect(text).not.toMatch(/Refresh OK|Refresh failing|No refresh token/)
  })
})
