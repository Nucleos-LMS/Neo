import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { TaskListPage } from './TaskListPage'
import { resetLabsCache } from './bots/labs'
import { SharedWithChip, shareInitials, rowShares } from '../components/SharedWithChip'

/* Each task card shows how many people the thread is shared with —
 * overlapping initials for the first few, "+N" for the rest, emails in the
 * title. Nothing at all when it isn't shared. */

const people = (n: number) =>
  Array.from({ length: n }, (_, i) => ({ email: `person${i}.x@example.com`, initials: `P${i}` }))

const TASKS = [
  { task_number: 51, title: 'Not shared', status: 'done', last_active_at: '2026-12-20T20:00:00Z' },
  { task_number: 52, title: 'Shared with two', status: 'done', last_active_at: '2026-12-20T19:00:00Z',
    shares: [{ email: 'pat.lee@example.com', name: 'Patricia Lee', initials: 'PL' },
             { email: 'sam@example.com', initials: 'S' }] },
  { task_number: 53, title: 'Shared with seven', status: 'done', last_active_at: '2026-12-20T18:00:00Z',
    shares: people(7) },
]

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  resetLabsCache()
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.includes('/api/labs')) return new Response(JSON.stringify({ labs_bots: false }))
    if (/\/api\/tasks(\?|$)/.test(url)) return new Response(JSON.stringify({ tasks: TASKS }))
    if (/\/api\/me(\?|$)/.test(url)) return new Response(JSON.stringify({ email: 'a@example.com', name: 'A' }))
    return new Response('[]')
  })
})
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

function card(title: string): HTMLElement {
  let el: HTMLElement | null = screen.getByText(title)
  while (el && !el.querySelector('.font-mono')) el = el.parentElement
  if (!el) throw new Error(`no card for ${title}`)
  return el
}

it('shows the chip only on shared threads, with "+N" past three', async () => {
  render(<MemoryRouter><TaskListPage /></MemoryRouter>)
  await screen.findByText('Shared with seven')

  expect(card('Not shared').querySelector('[data-shared-chip]')).toBeNull()

  const two = card('Shared with two').querySelector('[data-shared-chip]') as HTMLElement
  expect(two).toBeTruthy()
  expect([...two.querySelectorAll('[data-share-avatar]')].map(a => a.textContent)).toEqual(['PL', 'S'])
  expect(two.querySelector('[data-share-more]')).toBeNull()
  expect(two.querySelector('[data-share-more-phone]')).toBeNull()
  expect(two.getAttribute('title')).toBe(
    'Shared with 2 people: Patricia Lee <pat.lee@example.com>, sam@example.com')

  const seven = card('Shared with seven').querySelector('[data-shared-chip]') as HTMLElement
  expect(seven.querySelectorAll('[data-share-avatar]').length).toBe(3)
  expect(seven.querySelector('[data-share-more]')?.textContent).toBe('+4')
  // Phone width keeps two avatars (the third is sm-only) and counts the rest.
  const avatars = [...seven.querySelectorAll('[data-share-avatar]')]
  expect(avatars.map(a => a.className.includes('hidden sm:inline-flex'))).toEqual([false, false, true])
  expect(seven.querySelector('[data-share-more-phone]')?.textContent).toBe('+5')
  expect(seven.getAttribute('aria-label')).toContain('Shared with 7 people')
  expect(seven.getAttribute('title')).toContain('person6.x@example.com')

  // The title row keeps its truncation.
  expect(screen.getByText('Shared with seven').className).toContain('truncate')
})

it('renders nothing for no shares', () => {
  const { container } = render(<SharedWithChip shares={[]} />)
  expect(container.innerHTML).toBe('')
  const { container: c2 } = render(<SharedWithChip shares={undefined} />)
  expect(c2.innerHTML).toBe('')
})

it('three sharees: "+1" on a phone, no "+N" wider up', () => {
  render(<SharedWithChip shares={people(3)} />)
  expect(document.querySelector('[data-share-more-phone]')?.textContent).toBe('+1')
  expect(document.querySelector('[data-share-more]')).toBeNull()
})

it('one sharee reads "1 person"', () => {
  render(<SharedWithChip shares={[{ email: 'jordan@example.com' }]} />)
  expect(screen.getByRole('img', { name: 'Shared with 1 person: jordan@example.com' })).toBeTruthy()
  expect(document.querySelector('[data-share-avatar]')?.textContent).toBe('J')
})

it('initials fall back from name to email local part', () => {
  expect(shareInitials('jordan.rivera@example.com')).toBe('JR')
  expect(shareInitials('jordan@example.com')).toBe('J')
  expect(shareInitials('sam_de-luca+x@example.com')).toBe('SL')
  expect(shareInitials('x@y.com', 'Avery Quinn')).toBe('AQ')
  expect(shareInitials('')).toBe('?')
})

it('a row built from the thread header uses its shared_with emails', () => {
  expect(rowShares({ shared_with: ['a@b.com'] })).toEqual([{ email: 'a@b.com' }])
  expect(rowShares({})).toEqual([])
})
