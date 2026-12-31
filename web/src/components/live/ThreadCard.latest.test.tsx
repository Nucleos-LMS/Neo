import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../../lib/api'

vi.mock('../../lib/api', async orig => ({
  ...(await orig<typeof import('../../lib/api')>()),
  getThreadCard: vi.fn(),
}))

import { ThreadCard } from './ThreadCard'

const msg = (id: number, body: string, extra: Record<string, unknown> = {}) =>
  ({ id, kind: 'message', author: 'echo', body, created_at: '2026-11-20T03:00:00Z', ...extra })
const ask = (id: number, body: string) =>
  ({ id, kind: 'action_confirm', action_id: `a${id}`, body, confirmed: false })

function mount(payload: Record<string, unknown>) {
  vi.mocked(api.getThreadCard).mockResolvedValue(payload as never)
  render(
    <MemoryRouter initialEntries={['/tasks/7']}>
      <ThreadCard meta={{ type: 'thread', task: 42 }} hubTaskNumber={7} />
    </MemoryRouter>,
  )
}

describe('ThreadCard — only the most recent message', () => {
  beforeEach(() => vi.mocked(api.getThreadCard).mockReset())

  it('shows only the newest message of the exchange, never the older ones', async () => {
    mount({
      title: 'Org24', unread: false, is_live: false,
      tail: [msg(1, 'OLDER NEO ANSWER'), msg(2, 'my first reply', { author: 'owner', is_owner: true }),
        msg(3, 'my newest reply', { author: 'owner', is_owner: true })],
      cards: [],
    })
    await waitFor(() => expect(screen.getByText('my newest reply')).toBeTruthy())
    expect(screen.queryByText('OLDER NEO ANSWER')).toBeNull()
    expect(screen.queryByText('my first reply')).toBeNull()
    expect(document.querySelectorAll('[data-threadcard-latest]').length).toBe(1)
  })

  it('a long message is clamped in place, with no Show more expander', async () => {
    mount({ title: 't', tail: [msg(1, 'x'.repeat(4000))], cards: [] })
    await waitFor(() => expect(document.querySelector('[data-threadcard-latest]')).toBeTruthy())
    expect(document.querySelector('[data-threadcard-latest]')!.className).toContain('line-clamp-4')
    expect(screen.queryByText('Show more')).toBeNull()
  })

  it('only the newest pending card renders; the rest are a count that links to the thread', async () => {
    mount({ title: 't', tail: [msg(1, 'hi')], cards: [ask(10, 'OLD ASK ONE'), ask(11, 'OLD ASK TWO'), ask(12, 'NEWEST ASK')] })
    await waitFor(() => expect(screen.getByText('NEWEST ASK')).toBeTruthy())
    expect(screen.queryByText('OLD ASK ONE')).toBeNull()
    expect(screen.queryByText('OLD ASK TWO')).toBeNull()
    const more = screen.getByText('2 more cards in the thread')
    expect(more.closest('a')!.getAttribute('href')).toBe('/tasks/42')
  })

  it('a single pending card shows no "more" link', async () => {
    mount({ title: 't', tail: [msg(1, 'hi')], cards: [ask(10, 'ONLY ASK')] })
    await waitFor(() => expect(screen.getByText('ONLY ASK')).toBeTruthy())
    expect(document.querySelector('[data-threadcard-more-cards]')).toBeNull()
  })
})
