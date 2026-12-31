// @vitest-environment jsdom
import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const row = (email: string, extra = {}) => ({
  email, name: null, role: 'owner', provider: null, is_primary: true,
  stray_primary: false, status: 'active', last_seen_at: 1, created_at: 1, ...extra,
})
const h = vi.hoisted(() => ({ role: 'super_admin', removed: false, warning: undefined as string | undefined, remove: vi.fn(), restore: vi.fn() }))
vi.mock('../../lib/api', async orig => ({
  ...(await orig<object>()),
  getMe: async () => ({ role: h.role, email: 'boss@corp-a.example' }),
  getOrgMembers: async () => ({
    members: [row('boss@corp-a.example'),
      row('second@corp-a.example', { is_primary: false, role: 'super_admin' }),
      row('member@corp-a.example', { is_primary: false, role: 'member' }),
      ...(h.removed ? [] : [row('left@example.com', { stray_primary: true })])],
    removed_strays: h.removed ? ['left@example.com'] : [],
  }),
  removeMember: async (e: string) => { h.remove(e); h.removed = true; return { ok: true, email: e, warning: h.warning } },
  restoreStrayMember: async (e: string) => { h.restore(e); h.removed = false; return { ok: true, email: e } },
}))
import { OrgMembersPane } from './OrgPanes'

afterEach(() => { cleanup(); h.removed = false; h.role = 'super_admin'; h.warning = undefined; vi.clearAllMocks() })

test('a super admin removes the leftover row and puts it back', async () => {
  vi.spyOn(window, 'confirm').mockReturnValue(true)
  render(<OrgMembersPane />)
  const btn = await screen.findByLabelText('Remove left@example.com')
  expect(screen.queryByLabelText('Remove boss@corp-a.example')).toBeNull()
  fireEvent.click(btn)
  fireEvent.click(await screen.findByText('Put it back'))
  await waitFor(() => expect(h.restore).toHaveBeenCalledWith('left@example.com'))
  expect(h.remove).toHaveBeenCalledWith('left@example.com')
  expect(await screen.findByLabelText('Remove left@example.com')).toBeTruthy()
  expect(screen.queryByText('Put it back')).toBeNull()
})

test('an ordinary admin gets no Remove button on it', async () => {
  h.role = 'admin'
  render(<OrgMembersPane />)
  await screen.findByText('left by a test, never used')
  expect(screen.queryByLabelText('Remove left@example.com')).toBeNull()
})

test('only a super admin gets Remove on another super admin', async () => {
  render(<OrgMembersPane />)
  expect(await screen.findByLabelText('Remove second@corp-a.example')).toBeTruthy()
  cleanup()
  h.role = 'admin'
  render(<OrgMembersPane />)
  expect(await screen.findByLabelText('Remove member@corp-a.example')).toBeTruthy()
  expect(screen.queryByLabelText('Remove second@corp-a.example')).toBeNull()
})

test('the page says when some of their work could not be stopped', async () => {
  vi.spyOn(window, 'confirm').mockReturnValue(true)
  h.warning = 'Some of their work could not be stopped.'
  render(<OrgMembersPane />)
  fireEvent.click(await screen.findByLabelText('Remove member@corp-a.example'))
  expect(await screen.findByText(/could not be stopped/)).toBeTruthy()
  expect(screen.queryByLabelText('Remove member@corp-a.example')).toBeNull()
})
