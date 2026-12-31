import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { BotsRoster } from './BotsRoster'
import { BotHome } from './BotHome'
import { LabsGate } from './LabsGate'
import { AppNav } from '../../components/AppNav'
import { resetLabsCache } from './labs'
import { fixtureRoutes, MARKETING, MARKETING_DETAIL, ROUND_RUNNING } from './fixtures'

const HERE = dirname(fileURLToPath(import.meta.url))

type Handler = (url: string, init?: RequestInit) => Response | Promise<Response>
let calls: { url: string; method: string; body?: unknown }[] = []

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function stubFetch(routes: Record<string, unknown>, extra?: Handler) {
  calls = []
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.pathname : input.url
    const path = url.replace(/^https?:\/\/[^/]+/, '').split('?')[0]
    calls.push({ url: path, method: init?.method ?? 'GET', body: init?.body ? JSON.parse(String(init.body)) : undefined })
    if (extra) {
      const r = await extra(path, init)
      if (r) return r
    }
    if (path in routes) return json(routes[path])
    return json({ error: 'not_found' }, 404)
  })
}

function at(path: string, el: React.ReactNode, pattern = path) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path={pattern} element={el} />
        <Route path="/" element={<p>home page</p>} />
      </Routes>
    </MemoryRouter>,
  )
}

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  resetLabsCache()
})
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  localStorage.clear()
})

describe('labs flag', () => {
  it('nav shows Bots with a Labs badge when labs_bots is true', async () => {
    stubFetch(fixtureRoutes({ labs: true }))
    render(<MemoryRouter><AppNav /></MemoryRouter>)
    const link = await waitFor(() => {
      const l = document.querySelector('a[href="/bots"]')
      if (!l) throw new Error('no bots tab yet')
      return l as HTMLElement
    })
    expect(link.textContent).toContain('Labs')
  })

  it.each([
    ['false', () => json({ labs_bots: false })],
    ['a 500', () => json({}, 500)],
    ['a 404', () => json({}, 404)],
    ['a truthy non-true', () => json({ labs_bots: 'yes' })],
    ['a network error', () => { throw new TypeError('Failed to fetch') }],
  ])('nav hides Bots on %s (fail closed)', async (_name, labsResponse) => {
    stubFetch({}, path => (path === '/api/labs' ? labsResponse() : json([])))
    render(<MemoryRouter><AppNav /></MemoryRouter>)
    await waitFor(() => expect(calls.some(c => c.url === '/api/labs')).toBe(true))
    await act(async () => { await new Promise(r => setTimeout(r, 10)) })
    expect(document.querySelector('a[href="/bots"]')).toBeNull()
    expect(document.querySelector('a[href="/apps"]')).not.toBeNull()
  })

  it('LabsGate sends a user without the flag home', async () => {
    stubFetch(fixtureRoutes({ labs: false }))
    at('/bots', <LabsGate><BotsRoster /></LabsGate>)
    expect(await screen.findByText('home page')).toBeTruthy()
  })
})

describe('roster', () => {
  it('renders one card per bot with job, state, spend, grade and waiting count', async () => {
    stubFetch(fixtureRoutes())
    at('/bots', <BotsRoster />)
    const card = await screen.findByTestId('bot-card-marketing')
    expect(card.getAttribute('href')).toBe('/bots/marketing')
    const c = within(card)
    expect(c.getByText(MARKETING.job)).toBeTruthy()
    expect(c.getByTestId('bot-state').textContent).toContain('Active')
    expect(c.getByTestId('grade-chip').textContent).toBe('Passed 6/6')
    expect(c.getByText(/Waiting on you:/).parentElement?.textContent).toContain('1 item')
    expect(c.getByRole('meter').getAttribute('aria-valuetext')).toBe('$4.20 of $25.00')

    const qa = within(screen.getByTestId('bot-card-qa'))
    expect(qa.getByTestId('bot-state').textContent).toContain('Paused')
    expect(qa.getByText('Nothing waiting on you.')).toBeTruthy()
    expect(qa.getByTestId('grade-chip').textContent).toBe('Failed 1/6')
  })

  it('shows a clean empty state', async () => {
    stubFetch({ '/api/bots': { bots: [] } })
    at('/bots', <BotsRoster />)
    expect(await screen.findByText('No bots yet')).toBeTruthy()
  })
})

describe('bot home', () => {
  it('renders header, rounds, rhythm and clean empty states for memory/team/arc', async () => {
    stubFetch(fixtureRoutes())
    at('/bots/marketing', <BotHome />, '/bots/:slug')
    expect(await screen.findByRole('heading', { level: 2, name: 'Marketing' })).toBeTruthy()
    expect(screen.getByRole('button', { name: /Pause/ })).toBeTruthy()
    expect(screen.getByTestId('round-12')).toBeTruthy()
    expect(screen.getByText('Weekly plan, your sign-off')).toBeTruthy()
    expect(screen.getByText(/Nothing learned yet/)).toBeTruthy()
    // A Phase 1 backend has no team/live route: the grid falls back to the
    // (empty) static team list and explains what will appear there.
    expect((await screen.findByTestId('team-empty')).textContent).toContain('No team threads yet.')
    expect(screen.getByTestId('plan-empty').textContent).toContain('No arc planned yet.')
    // Charter collapsed by default, expands on tap.
    const toggle = screen.getByRole('button', { name: 'Charter' })
    expect(toggle.getAttribute('aria-expanded')).toBe('false')
    fireEvent.click(toggle)
    expect(screen.getByText(/Spell product names exactly/)).toBeTruthy()
  })

  it('Run round now posts the picked kind, defaulting to weekly_plan, and lists the new round', async () => {
    stubFetch(fixtureRoutes(), (path, init) =>
      path === '/api/bots/marketing/rounds' && init?.method === 'POST' ? json({ round: ROUND_RUNNING }) : (undefined as unknown as Response))
    at('/bots/marketing', <BotHome />, '/bots/:slug')
    const kind = (await screen.findByLabelText('Round kind')) as HTMLSelectElement
    expect(kind.value).toBe('weekly_plan')
    fireEvent.click(screen.getByRole('button', { name: /Run round now/ }))
    await screen.findByTestId('round-13')
    expect(calls.find(c => c.method === 'POST')).toEqual({ url: '/api/bots/marketing/rounds', method: 'POST', body: { kind: 'weekly_plan' } })
    // A live round disables the button so a second tap cannot double-spend.
    expect((screen.getByRole('button', { name: /Round in progress/ }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('offers a bot\'s own custom rhythm kind instead of the generic list', async () => {
    // A bot can name its rhythm anything (bots.py _KIND_RX); the manual
    // trigger must offer THAT kind, not just weekly_plan/daily_check/
    // monthly_review, or every round with a custom kind 400s with
    // "<bot> has no '<kind>' rhythm." (seen live on a support bot, whose
    // only rhythm is kind="morning_scan").
    const detail = {
      ...MARKETING_DETAIL,
      rhythms: [
        { id: 7, kind: 'morning_scan', every: 'weekdays', at: '08:00', tz: 'PT', model: 'sonnet', signoff: true, next_fire_at: null },
      ],
    }
    stubFetch({ ...fixtureRoutes(), '/api/bots/marketing': detail }, (path, init) =>
      path === '/api/bots/marketing/rounds' && init?.method === 'POST' ? json({ round: ROUND_RUNNING }) : (undefined as unknown as Response))
    at('/bots/marketing', <BotHome />, '/bots/:slug')
    const kind = (await screen.findByLabelText('Round kind')) as HTMLSelectElement
    expect(kind.value).toBe('morning_scan')
    expect(within(kind).queryByText('Weekly plan')).toBeNull()
    expect(within(kind).getByText('Morning scan')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /Run round now/ }))
    await screen.findByTestId('round-13')
    expect(calls.find(c => c.method === 'POST')).toEqual({ url: '/api/bots/marketing/rounds', method: 'POST', body: { kind: 'morning_scan' } })
  })

  it('polls every 5s while a round is live and stops once it is graded', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let live = true
    stubFetch({}, path => {
      if (path === '/api/bots/marketing') return json(live ? fixtureRoutes({ live: true })[path] : MARKETING_DETAIL)
      return json({}, 404)
    })
    at('/bots/marketing', <BotHome />, '/bots/:slug')
    await screen.findByTestId('round-13')
    const gets = () => calls.filter(c => c.url === '/api/bots/marketing').length
    expect(gets()).toBe(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(gets()).toBe(2)
    live = false
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(gets()).toBe(3)
    await waitFor(() => expect(screen.queryByTestId('round-13')).toBeNull())
    await act(async () => { await vi.advanceTimersByTimeAsync(15000) })
    expect(gets()).toBe(3)
  })

  it('pause posts to /pause and flips the state', async () => {
    stubFetch(fixtureRoutes(), (path, init) =>
      path === '/api/bots/marketing/pause' && init?.method === 'POST'
        ? json({ bot: { ...MARKETING, state: 'paused' } })
        : (undefined as unknown as Response))
    at('/bots/marketing', <BotHome />, '/bots/:slug')
    fireEvent.click(await screen.findByRole('button', { name: /Pause/ }))
    expect(await screen.findByRole('button', { name: /Resume/ })).toBeTruthy()
  })

  it('round sheet shows output markdown and the L1/L2 checklist', async () => {
    stubFetch(fixtureRoutes())
    at('/bots/marketing', <BotHome />, '/bots/:slug')
    fireEvent.click(await screen.findByTestId('round-12'))
    const dialog = await screen.findByRole('dialog')
    await within(dialog).findByTestId('round-output')
    expect(within(dialog).getByRole('heading', { name: '1. State of play' })).toBeTruthy()
    expect(within(dialog).getByText('6/6 passed')).toBeTruthy()
    expect(within(dialog).getByText('1/2 passed')).toBeTruthy()
    const failed = within(dialog).getAllByTestId('check').filter(li => li.dataset.ok === 'false')
    expect(failed.map(li => li.textContent)).toEqual([expect.stringContaining('holiday_aware')])
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close round' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })
})

describe('house rules', () => {
  const files = readdirSync(HERE).filter(f => /\.(ts|tsx)$/.test(f) && statSync(join(HERE, f)).isFile())

  it('fixtures are never imported by runtime code', () => {
    const runtime = files.filter(f => !/\.test\.tsx?$/.test(f) && f !== 'fixtures.ts' && f !== 'preview.tsx')
    for (const f of runtime) expect(readFileSync(join(HERE, f), 'utf8'), f).not.toMatch(/from '\.\/fixtures'/)
  })

  it('no em or en dashes in Bots source', () => {
    for (const f of files) expect(readFileSync(join(HERE, f), 'utf8'), f).not.toMatch(/[\u2013\u2014]/)
  })
})
