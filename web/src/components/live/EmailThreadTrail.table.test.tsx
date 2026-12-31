import { expect, it, afterEach } from 'vitest'
import { render, cleanup } from '@testing-library/react'

import { ThreadSince } from './EmailThreadTrail'
import type { ThreadMessage } from '../../lib/api'

// A sent table mail shown in the conversation trail must keep its
// table, not "#AppBlockerWaiting on..." with every cell run together.

afterEach(() => cleanup())

const base: ThreadMessage = {
  id: 'm1',
  from: { name: 'Owner', email: 'owner@example.org' },
  to: [], cc: [],
  date: '2026-12-21T15:25:00Z',
  subject: 'Blockers', snippet: 'Open items',
  body: '#AppBlocker\n2Product1Waiting',
  is_draft: false,
  attachments: [],
}

function expand(container: HTMLElement) {
  ;(container.querySelector('button') as HTMLButtonElement).click()
}

it('renders a trail message with body_html as a real table, sanitized', async () => {
  const msg = { ...base, body_html: '<table><tr><td>2</td><td>Product1</td></tr></table><img src=x onerror="alert(1)">' }
  const { container, findAllByRole } = render(<ThreadSince messages={[msg]} />)
  expand(container)
  const cells = await findAllByRole('cell')
  expect(cells.map(c => c.textContent)).toEqual(['2', 'Product1'])
  expect(container.querySelector('img')).toBeNull()
})

it('falls back to the plain body when there is no body_html', async () => {
  const { container, findByText } = render(<ThreadSince messages={[base]} />)
  expand(container)
  expect(container.querySelector('table')).toBeNull()
  await findByText(/Product1/)
})
