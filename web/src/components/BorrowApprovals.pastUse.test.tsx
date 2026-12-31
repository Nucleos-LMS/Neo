import { afterEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import * as api from '../lib/api'
import { BorrowApprovals } from './BorrowApprovals'

afterEach(() => { vi.restoreAllMocks() })

const past = [
  { slug: 'tracker', label: 'Tracker', person: 'b@example.com', last_used: 1_700_000_000 },
  { slug: 'tracker', label: 'Tracker', person: 'c@example.com', last_used: null },
]
const reply = (p: typeof past) => ({ incoming: [], outgoing: [], granted: [], past: p })

it('lists who used a shared sign-in before, says what holds until then, and takes the answers', async () => {
  vi.spyOn(api, 'getBorrowRequests').mockResolvedValueOnce(reply(past)).mockResolvedValue(reply(past.slice(1)))
  const say = vi.spyOn(api, 'answerPastUse').mockResolvedValue({ ok: true })
  render(<BorrowApprovals />)
  expect(await screen.findByText(/Until you answer, their\s+Neo can’t use them/)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Refuse b@example.com for Tracker' }))
  await waitFor(() => expect(screen.queryByText('b@example.com')).toBeNull())
  expect(say).toHaveBeenLastCalledWith('tracker', 'b@example.com', false)
  fireEvent.click(screen.getByRole('button', { name: 'Approve c@example.com for Tracker' }))
  await waitFor(() => expect(say).toHaveBeenLastCalledWith('tracker', 'c@example.com', true))
})

it('approves everybody with one button', async () => {
  vi.spyOn(api, 'getBorrowRequests').mockResolvedValueOnce(reply(past)).mockResolvedValue(reply([]))
  const say = vi.spyOn(api, 'answerPastUse').mockResolvedValue({ ok: true })
  const { container } = render(<BorrowApprovals />)
  fireEvent.click(await screen.findByRole('button', { name: 'Approve all 2' }))
  await waitFor(() => expect(container.textContent).toBe(''))
  expect(say.mock.calls).toEqual([['tracker', 'b@example.com', true], ['tracker', 'c@example.com', true]])
})
