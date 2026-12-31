import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

import { TopBar } from './TopBar'

/* The chrome inside the bar (AccountMenu, NotificationBell) fetches on
 * mount; give it real shapes so nothing throws during render. */
const ME = {
  email: 'alex@example.com',
  name: 'Alex Example',
  provider: 'google',
  role: 'super_admin',
  accounts: [{ email: 'alex@example.com', name: 'Alex Example', provider: 'google' }],
}

beforeEach(() => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      let body: unknown = {}
      if (url.includes('/me')) body = ME
      else if (url.includes('/notifications')) body = { notifications: [], unread: 0 }
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }),
  )
})

function before(a: Element, b: Element): boolean {
  return (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0
}

function renderBar(extra: Partial<React.ComponentProps<typeof TopBar>> = {}) {
  return render(
    <MemoryRouter>
      <TopBar
        title="Files"
        lead={<a href="/apps" aria-label="Back to Apps">back</a>}
        meta="3 files"
        actions={<button type="button">Page action</button>}
        {...extra}
      >
        <div data-testid="second-row">search</div>
      </TopBar>
    </MemoryRouter>,
  )
}

describe('TopBar', () => {
  it('lays the slots out in one fixed order: account, bell, lead, title, tabs, actions', async () => {
    renderBar()
    const account = await screen.findByLabelText('Account menu')
    const bell = screen.getByLabelText('Notifications')
    const lead = screen.getByLabelText('Back to Apps')
    const title = screen.getByRole('heading', { level: 1, name: 'Files' })
    const tabs = screen.getByRole('navigation')
    const action = screen.getByRole('button', { name: 'Page action' })

    expect(before(account, bell)).toBe(true)
    expect(before(bell, lead)).toBe(true)
    expect(before(lead, title)).toBe(true)
    expect(before(title, tabs)).toBe(true)
    expect(before(tabs, action)).toBe(true)
  })

  it('keeps the tabs in their own centre track, with the page actions in the right one', () => {
    const { container } = renderBar()
    const row = container.querySelector('[data-top-bar-row]')!
    expect(row.children).toHaveLength(3)
    expect(row.children[0]).toHaveAttribute('data-top-bar-slot', 'left')
    expect(row.children[1].tagName).toBe('NAV')
    expect(row.children[2]).toHaveAttribute('data-top-bar-slot', 'actions')
    // The centre track is sized to the tabs; the outer two share the rest.
    expect(row.className).toContain('grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)]')
    // Nothing in the nav may push itself around inside its track.
    expect(row.children[1].className).not.toContain('ml-auto')
  })

  it('renders the second row under the control row, not inside it', () => {
    const { container } = renderBar()
    const row = container.querySelector('[data-top-bar-row]')!
    const second = screen.getByTestId('second-row')
    expect(row.contains(second)).toBe(false)
    expect(container.querySelector('header')!.contains(second)).toBe(true)
  })

  it('always shows the tabs, even on a screen that passes no actions and no lead', () => {
    render(
      <MemoryRouter>
        <TopBar title="Settings" />
      </MemoryRouter>,
    )
    expect(screen.getByRole('navigation')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /Home/ })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /Tasks/ })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /Apps/ })).toBeInTheDocument()
  })

  // Avery: in the task-list lane beside an open thread (~260px on a
  // desktop viewport) the sm: tab labels made the tabs wide enough to draw
  // over the notifications bell. Compact = icon-only tabs, and the left track
  // never shrinks below the account menu + bell.
  it('compact: icon-only tabs and a left track that cannot shrink under the bell', async () => {
    const { container } = renderBar({ compact: true })
    await screen.findByLabelText('Account menu')
    expect(screen.getByLabelText('Notifications')).toBeInTheDocument()
    const nav = screen.getByRole('navigation')
    for (const label of nav.querySelectorAll('span')) {
      expect(label.className).toContain('sr-only')
    }
    const row = container.querySelector('[data-top-bar-row]')!
    expect(row.className).toContain('minmax(min-content,1fr)')
    // Tabs keep their accessible names.
    expect(screen.getByRole('link', { name: /Tasks/ })).toBeInTheDocument()
  })
})
