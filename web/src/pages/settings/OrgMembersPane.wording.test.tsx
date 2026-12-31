// @vitest-environment jsdom
import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

const row = (email: string, extra = {}) => ({
  email, name: null, role: 'member', provider: null, is_primary: false,
  stray_primary: false, status: 'active', last_seen_at: 1, created_at: 1, ...extra,
})
const h = vi.hoisted(() => ({ me: 'admin@corp-a.example', given: 'guest' }))
vi.mock('../../lib/api', async orig => ({
  ...(await orig<object>()),
  getMe: async () => ({ role: 'admin', email: h.me }),
  getOrgMembers: async () => ({
    members: [row('boss@corp-a.example', { is_primary: true, role: 'owner' }),
      row('admin@corp-a.example', { role: 'admin' })],
    removed_strays: [],
  }),
  inviteMember: async (email: string) => ({ member: row(email, { role: h.given }), email_sent: true }),
}))
import { OrgMembersPane } from './OrgPanes'

afterEach(() => { cleanup(); h.me = 'admin@corp-a.example'; h.given = 'guest' })

test.each([['Admin@Corp-A.example', 'admin@corp-a.example'],
  ['boss@corp-a.example', 'boss@corp-a.example']])('"You" marks the person signed in: %s', async (me, mine) => {
  h.me = me
  render(<OrgMembersPane />)
  const badges = await screen.findAllByText('You')
  expect(badges).toHaveLength(1)
  expect(badges[0].closest('li')!.textContent).toContain(mine)
})

test.each([['guest', true], ['member', false]])('an invite that became a %s says so only for a guest', async (given, told) => {
  h.given = given
  render(<OrgMembersPane />)
  const box = await screen.findByPlaceholderText(/@/)
  fireEvent.change(box, { target: { value: 'pat@outside.example' } })
  fireEvent.click(screen.getByRole('button', { name: /invite/i }))
  const flash = await screen.findByText(/Invited pat@outside\.example/)
  expect(/They are a guest/.test(flash.textContent!)).toBe(told)
})
