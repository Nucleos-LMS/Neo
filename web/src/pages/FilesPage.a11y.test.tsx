import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

import { expectNoAxeViolations } from '../test/axe'
/* Imported statically, not with `await import(...)` inside the test. The
 * page pulls in the whole app chrome (AccountMenu, NotificationBell,
 * AppNav); transforming that graph took seconds, and under a dynamic import
 * that cost lands inside the test's own timeout, which made this file fail
 * roughly one run in three for reasons that had nothing to do with the
 * markup. Static import pays it once, during collection. */
import { FilesPage } from './FilesPage'

/* A whole page, not just the primitives.
 *
 * §9 of the build spec asks for "axe-core reports zero violations"; the CR
 * recorded that it could not run, because web had
 * no test runner at all. This is that acceptance test, on a page small
 * enough to render honestly: FilesPage reads one endpoint and renders a
 * chip row, source banners, and a file list — a header, a nav, buttons,
 * links and status pills, which is the structural vocabulary the rest of
 * the app repeats.
 *
 * The fetch layer is stubbed at `fetch` rather than at `lib/api`, so the
 * real request/parse path runs and a payload shape change shows up here.
 */

const FILES = {
  files: [
    {
      id: 'f1',
      name: 'Q4 pricing.xlsx',
      source: 'drive',
      folder: 'Finance',
      modified: '2026-10-20T17:04:00Z',
      url: 'https://example.invalid/f1',
    },
    {
      id: 'f2',
      name: 'Security review.docx',
      source: 'sharepoint',
      folder: 'Compliance',
      modified: '2026-10-19T09:12:00Z',
      url: 'https://example.invalid/f2',
    },
  ],
  errors: [],
}

/* The page's chrome (AccountMenu, NotificationBell, AppNav) reads these.
 * `/me` is given a real shape on purpose: AccountMenu does
 * `a.email.toLowerCase()` on a fallback entry built from `me.email`, so a
 * `{}` body throws during render and would have made the axe assertions
 * below pass against a blank container. */
const ME = {
  email: 'alex@example.com',
  name: 'Alex Example',
  provider: 'google',
  role: 'super_admin',
  accounts: [{ email: 'alex@example.com', name: 'Alex Example', provider: 'google' }],
}

function stubFetch(payload: unknown = FILES) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      let body: unknown = {}
      if (url.includes('/files')) body = payload
      else if (url.includes('/me')) body = ME
      else if (url.includes('/notifications')) body = { notifications: [], unread: 0 }
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }),
  )
}

function renderFiles() {
  return render(
    <MemoryRouter>
      <FilesPage />
    </MemoryRouter>,
  )
}

describe('FilesPage accessibility', () => {
  beforeEach(() => {
    stubFetch()
  })

  it('renders its files', async () => {
    renderFiles()
    // Proves the axe run below has real markup to judge, not an error state.
    expect(await screen.findByText('Q4 pricing.xlsx')).toBeInTheDocument()
  })

  it('reports zero axe violations once loaded', async () => {
    const { container } = renderFiles()
    await screen.findByText('Q4 pricing.xlsx')
    await expectNoAxeViolations(container)
  })

  it('reports zero axe violations while still loading', async () => {
    // The empty/loading frame is a different DOM and ships its own
    // violations if the skeleton has unlabelled controls.
    const { container } = renderFiles()
    await expectNoAxeViolations(container)
    // Let the in-flight fetch land before the test ends, or React logs an
    // "update not wrapped in act(...)" after the assertion has passed.
    await screen.findByText('Q4 pricing.xlsx')
  })

  it('every control on the page has an accessible name', async () => {
    renderFiles()
    await screen.findByText('Q4 pricing.xlsx')
    const unnamed = [
      ...screen.queryAllByRole('button'),
      ...screen.queryAllByRole('link'),
    ].filter(el => !(el.textContent?.trim() || el.getAttribute('aria-label')))
    expect(unnamed.map(el => el.outerHTML)).toEqual([])
  })
})
