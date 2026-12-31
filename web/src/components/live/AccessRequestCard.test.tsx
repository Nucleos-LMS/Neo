import { afterEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../../lib/api'
import { DraftCard } from './DraftCard'

/* Cross-user requests: a decision card relays the reply, a
 * bundle can approve a subset, and only app/device items get "This run only". */

afterEach(() => vi.restoreAllMocks())

const show = (meta: Record<string, unknown>) => render(<MemoryRouter>
  <DraftCard meta={{ type: 'access_request', request_id: 'ar_1', requester: 'skyler@example.com', ...meta } as never}
    sending={false} sent={false} onSend={() => {}} />
</MemoryRouter>)

it('a decision shows the question, Decline/Approve only, and sends the reply', async () => {
  const decide = vi.spyOn(api, 'decideAccessRequest').mockResolvedValue({ ok: true, status: 'approved' })
  show({ resource: 'decision', run_capable: false,
    items: [{ resource: 'decision', id: 'q-1', label: 'Which OU?', question: 'Which OU for the new laptops?' }] })
  expect(screen.getByText('Which OU for the new laptops?')).toBeTruthy()
  expect(screen.queryByRole('button', { name: /this run only/i })).toBeNull()
  fireEvent.change(screen.getByPlaceholderText(/optional reply/i), { target: { value: 'Use Staff/Laptops' } })
  fireEvent.click(screen.getByRole('button', { name: /^approve$/i }))
  await waitFor(() => expect(decide).toHaveBeenCalledWith('ar_1', 'approve', 'standing',
    { reply: 'Use Staff/Laptops', items: undefined }))
  await waitFor(() => expect(screen.getByText('Approved')).toBeTruthy())
})

it('a bundle approves only the ticked items', async () => {
  const decide = vi.spyOn(api, 'decideAccessRequest').mockResolvedValue({ ok: true, status: 'approved', item_status: ['approved', 'denied'] })
  show({ resource: 'bundle', run_capable: true, scope: 'run', items: [
    { resource: 'app', id: 'money', label: 'Money Reader' },
    { resource: 'thread', id: '12', label: 'thread #12' }] })
  fireEvent.click(screen.getByLabelText('Approve thread #12'))
  fireEvent.click(screen.getByRole('button', { name: /this run only/i }))
  await waitFor(() => expect(decide).toHaveBeenCalledWith('ar_1', 'approve', 'run', { reply: undefined, items: [0] }))
})

it('shows the real id next to the name, on a request and on a share card', () => {
  const { unmount } = show({ resource: 'app', id: 'payroll', label: 'Lunch menu' })
  expect(screen.getByText('payroll')).toBeTruthy()
  unmount()
  render(<MemoryRouter><DraftCard meta={{ type: 'share', kind: 'device', device_id: 'paired-7', label: 'Old printer', email: 'sam@example.org' } as never}
    sending={false} sent={false} onSend={() => {}} /></MemoryRouter>)
  expect(screen.getByText('Device')).toBeTruthy()
  expect(screen.getByText('paired-7')).toBeTruthy()
  expect(screen.getByText('sam@example.org')).toBeTruthy()       // only "email" was set
})
