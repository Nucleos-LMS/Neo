import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { render, cleanup, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { DraftCard } from './DraftCard'

vi.mock('../../lib/api', async importOriginal => {
  const orig = await importOriginal<typeof import('../../lib/api')>()
  return { ...orig, getDraftStatus: vi.fn(async () => ({})) }
})
beforeEach(() => { vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 }))) })
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const card = () => (
  <DraftCard
    meta={{ type: 'selfmod', branch: 'selfmod/landing-page-robot-2026-12-10', sha: 'cce40c7aaaa', title: 'Landing page robot', commits: ['x'] } as never}
    sending={false} sent={false} onSend={() => {}} taskNumber={3695} draftId="selfmod--x"
  />
)

describe('selfmod card build link', () => {
  it('the branch name links to its build details page', () => {
    render(<MemoryRouter>{card()}</MemoryRouter>)
    const a = screen.getByTestId('selfmod-build-link')
    expect(a.getAttribute('href')).toBe('/settings/build/selfmod/landing-page-robot-2026-12-10')
    expect(a.textContent).toBe('selfmod/landing-page-robot-2026-12-10')
  })
  it('outside a router it renders the name as plain text, not a crash', () => {
    render(card())
    expect(screen.queryByTestId('selfmod-build-link')).toBeNull()
    expect(screen.getByText('selfmod/landing-page-robot-2026-12-10')).toBeTruthy()
  })
})
