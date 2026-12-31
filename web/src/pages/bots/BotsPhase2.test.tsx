import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { BotHome } from './BotHome'
import { resetLabsCache } from './labs'
import { buildEvery, everyLabel, parseEvery } from './format'
import { applyPatch, restoreFields } from './useBot'
import { EVENTS, MARKETING_DETAIL_P2, MARKETING_P2, fixtureRoutesP2 } from './fixtures'
import { sortTeam } from '../../components/bots/TeamGrid'
import { filterEvents } from '../../components/bots/DecidedFeed'
import {
  BotBubbleMarks, botMessageIds, resetBotThreadCache, useBotThread,
} from '../../components/bots/BotThread'
import { TEAM_LIVE } from './fixtures'

const HERE = dirname(fileURLToPath(import.meta.url))
const COMPONENTS = join(HERE, '../../components/bots')

type Handler = (url: string, init?: RequestInit) => Response | undefined | Promise<Response | undefined>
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
    if ((init?.method ?? 'GET') === 'GET' && path in routes) return json(routes[path])
    return json({ error: 'not_found' }, 404)
  })
}

const writes = () => calls.filter(c => c.method !== 'GET')

function home() {
  return render(
    <MemoryRouter initialEntries={['/bots/marketing']}>
      <Routes><Route path="/bots/:slug" element={<BotHome />} /></Routes>
    </MemoryRouter>,
  )
}

/** Neo the PATCH back as a success, like the backend. */
const okPatch: Handler = (path, init) => {
  if (path === '/api/bots/marketing' && init?.method === 'PATCH') {
    const b = JSON.parse(String(init.body))
    return json({ bot: { ...MARKETING_P2, ...b }, charter: { ...MARKETING_DETAIL_P2.charter, ...b } })
  }
  return undefined
}

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  resetLabsCache()
  resetBotThreadCache()
})
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  localStorage.clear()
})

describe('cadence helpers', () => {
  it.each(['min:30', 'day', 'week:MON', 'week:FRI', 'month', 'quarter'])('round-trips %s', e => {
    expect(buildEvery(parseEvery(e))).toBe(e)
  })
  it('labels cadences in words', () => {
    expect(everyLabel('min:30')).toBe('Every 30 min')
    expect(everyLabel('min:120')).toBe('Every 2h')
    expect(everyLabel('week:MON')).toBe('Weekly on Mon')
    expect(everyLabel('quarter')).toBe('Quarterly')
  })
})

describe('optimistic patch helpers', () => {
  it('restoreFields puts back only the touched fields, including absent ones', () => {
    const prev = { ...MARKETING_DETAIL_P2, charter: { job: 'j' } }
    const optimistic = applyPatch(prev, { persona: 'new', weekly_cap_usd: 99 })
    const other = applyPatch(optimistic, { name: 'Renamed' }) // a concurrent edit
    const back = restoreFields(other, prev, { persona: 'new', weekly_cap_usd: 99 })
    expect('persona' in back.charter).toBe(false)
    expect(back.bot.weekly_cap_usd).toBe(prev.bot.weekly_cap_usd)
    expect(back.bot.name).toBe('Renamed')
  })
})

describe('editable bot page', () => {
  it('tap-to-edit name saves optimistically with a PATCH', async () => {
    let release!: () => void
    stubFetch(fixtureRoutesP2(), async (path, init) => {
      if (init?.method === 'PATCH') { await new Promise<void>(r => { release = r }); return okPatch(path, init) }
      return undefined
    })
    home()
    fireEvent.click(await screen.findByTestId('edit-name'))
    const input = screen.getByRole('textbox', { name: 'Name' })
    fireEvent.change(input, { target: { value: 'Growth' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    // Shows at once, before the server answers.
    expect(screen.getByRole('heading', { level: 2, name: 'Growth' })).toBeTruthy()
    await waitFor(() => expect(writes()).toEqual([{ url: '/api/bots/marketing', method: 'PATCH', body: { name: 'Growth' } }]))
    await act(async () => { release() })
    expect(screen.getByRole('heading', { level: 2, name: 'Growth' })).toBeTruthy()
  })

  it('a 422 rolls the value back and shows the server sentence inline, keeping what was typed', async () => {
    stubFetch(fixtureRoutesP2(), (_p, init) =>
      init?.method === 'PATCH' ? json({ error: 'The weekly cap must be at least $1.' }, 422) : undefined)
    home()
    fireEvent.click(await screen.findByRole('button', { name: 'Charter' }))
    fireEvent.click(screen.getByTestId('cap-edit'))
    const input = screen.getByRole('textbox', { name: 'Weekly cap' })
    fireEvent.change(input, { target: { value: '900' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    const alert = await screen.findByText('The weekly cap must be at least $1.')
    expect(alert.getAttribute('role')).toBe('alert')
    expect((screen.getByRole('textbox', { name: 'Weekly cap' }) as HTMLInputElement).value).toBe('900')
    expect(screen.getAllByRole('meter')[0].getAttribute('aria-valuetext')).toBe('$4.20 of $25.00')
  })

  it('local validation refuses a bad cap without a request', async () => {
    stubFetch(fixtureRoutesP2())
    home()
    fireEvent.click(await screen.findByRole('button', { name: 'Charter' }))
    fireEvent.click(screen.getByTestId('cap-edit'))
    const input = screen.getByRole('textbox', { name: 'Weekly cap' })
    fireEvent.change(input, { target: { value: 'lots' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(screen.getByRole('alert').textContent).toMatch(/dollar amount/)
    expect(writes()).toEqual([])
  })

  it('rules list: add, edit and delete each save the whole list', async () => {
    stubFetch(fixtureRoutesP2(), okPatch)
    home()
    fireEvent.click(await screen.findByRole('button', { name: 'Charter' }))
    const rules = within(screen.getByTestId('rules-editor'))
    fireEvent.click(rules.getByRole('button', { name: /Add rule/ }))
    const input = rules.getByRole('textbox', { name: 'New rule' })
    fireEvent.change(input, { target: { value: 'Every post names one outcome.' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(writes()).toHaveLength(1))
    const sent = writes()[0].body as { rules: string[] }
    expect(sent.rules).toHaveLength(5)
    expect(sent.rules[4]).toBe('Every post names one outcome.')
    fireEvent.click(rules.getByRole('button', { name: 'Delete rule 1' }))
    await waitFor(() => expect(writes()).toHaveLength(2))
    expect((writes()[1].body as { rules: string[] }).rules).toHaveLength(4)
    expect(rules.queryByText('No em or en dashes in any copy.')).toBeNull()
  })

  it('autonomy toggle patches and shows the change', async () => {
    stubFetch(fixtureRoutesP2(), okPatch)
    home()
    const ask = within(await screen.findByTestId('autonomy')).getByRole('radio', { name: 'Ask' })
    fireEvent.click(ask)
    expect(ask.getAttribute('aria-checked')).toBe('true')
    await waitFor(() => expect(writes()[0]).toEqual({ url: '/api/bots/marketing', method: 'PATCH', body: { autonomy: 'ask' } }))
  })

  it('hides the autonomy toggle on a Phase 1 backend', async () => {
    stubFetch(fixtureRoutesP2(), path => (path === '/api/bots/marketing'
      ? json({ ...MARKETING_DETAIL_P2, bot: { ...MARKETING_P2, autonomy: undefined } }) : undefined))
    home()
    await screen.findByTestId('edit-name')
    expect(screen.queryByTestId('autonomy')).toBeNull()
  })
})

describe('rhythm editor', () => {
  it('edits cadence, model (with a cost hint) and saves a PATCH', async () => {
    stubFetch(fixtureRoutesP2(), (path, init) =>
      init?.method === 'PATCH' && path === '/api/bots/marketing/rhythms/1'
        ? json({ rhythm: { ...MARKETING_DETAIL_P2.rhythms[0], ...JSON.parse(String(init.body)) } }) : undefined)
    home()
    fireEvent.click(await screen.findByTestId('rhythm-1'))
    const dialog = await screen.findByRole('dialog')
    const d = within(dialog)
    fireEvent.click(d.getByRole('radio', { name: 'Every N min' }))
    fireEvent.change(d.getByLabelText('Minutes between runs'), { target: { value: '45' } })
    fireEvent.change(d.getByLabelText('Model'), { target: { value: 'haiku' } })
    expect(d.getByTestId('model-hint').textContent).toMatch(/lowest cost/)
    fireEvent.click(d.getByRole('switch', { name: 'Needs your sign-off' }))
    fireEvent.click(d.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(writes()).toEqual([{
      url: '/api/bots/marketing/rhythms/1', method: 'PATCH',
      body: { kind: 'weekly_plan', every: 'min:45', at: '08:00', tz: 'PT', model: 'haiku', signoff: false, enabled: true },
    }])
  })

  it('a 422 keeps the sheet open with the sentence and rolls the card back', async () => {
    stubFetch(fixtureRoutesP2(), (_p, init) =>
      init?.method === 'PATCH' ? json({ error: 'Weekly rounds need a time like 07:00.' }, 422) : undefined)
    home()
    fireEvent.click(await screen.findByTestId('rhythm-2'))
    const d = within(await screen.findByRole('dialog'))
    fireEvent.click(d.getByRole('radio', { name: 'Quarterly' }))
    fireEvent.click(d.getByRole('button', { name: 'Save' }))
    expect((await d.findByRole('alert')).textContent).toBe('Weekly rounds need a time like 07:00.')
    expect(within(screen.getByTestId('rhythm-2')).getByText(/^Daily ·/)).toBeTruthy()
  })

  it('adds a rhythm with POST', async () => {
    stubFetch(fixtureRoutesP2(), (path, init) =>
      init?.method === 'POST' && path === '/api/bots/marketing/rhythms'
        ? json({ rhythm: { id: 9, next_fire_at: null, ...JSON.parse(String(init.body)) } }) : undefined)
    home()
    fireEvent.click(await screen.findByRole('button', { name: /Add rhythm/ }))
    const d = within(await screen.findByRole('dialog'))
    fireEvent.change(d.getByLabelText('What it does'), { target: { value: 'Heartbeat' } })
    fireEvent.click(d.getByRole('radio', { name: 'Weekly' }))
    fireEvent.click(d.getByRole('radio', { name: 'Fri' }))
    fireEvent.click(d.getByRole('button', { name: 'Add' }))
    await screen.findByTestId('rhythm-9')
    expect(writes()[0].body).toMatchObject({ kind: 'heartbeat', every: 'week:FRI', model: 'sonnet', enabled: true })
  })

  it('delete needs a confirm, then DELETEs', async () => {
    stubFetch(fixtureRoutesP2(), (_p, init) => (init?.method === 'DELETE' ? json({ ok: true }) : undefined))
    home()
    fireEvent.click(await screen.findByTestId('rhythm-2'))
    const d = within(await screen.findByRole('dialog'))
    fireEvent.click(d.getByRole('button', { name: 'Delete' }))
    expect(writes()).toEqual([])
    expect(d.getByText('Delete this rhythm for good?')).toBeTruthy()
    fireEvent.click(d.getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(screen.queryByTestId('rhythm-2')).toBeNull())
    expect(writes()).toEqual([{ url: '/api/bots/marketing/rhythms/2', method: 'DELETE', body: undefined }])
  })

  it('the enable switch on a card PATCHes enabled and rolls back on failure', async () => {
    stubFetch(fixtureRoutesP2(), (_p, init) => (init?.method === 'PATCH' ? json({}, 500) : undefined))
    home()
    const sw = await screen.findByRole('switch', { name: 'Daily check enabled' })
    expect(sw.getAttribute('aria-checked')).toBe('false')
    fireEvent.click(sw)
    expect(sw.getAttribute('aria-checked')).toBe('true')
    await waitFor(() => expect(sw.getAttribute('aria-checked')).toBe('false'))
    expect(writes()[0].body).toEqual({ enabled: true })
    expect(screen.getByRole('alert').textContent).toMatch(/Something went wrong/)
  })
})

describe('memory', () => {
  it('edits a fact and forgets one behind a confirm', async () => {
    stubFetch(fixtureRoutesP2(), (_p, init) => (init?.method === 'PATCH' || init?.method === 'DELETE' ? json({ ok: true }) : undefined))
    home()
    const m7 = within(await screen.findByTestId('memory-7'))
    fireEvent.click(m7.getByRole('button', { name: /concrete outcome/ }))
    const input = m7.getByRole('textbox', { name: 'Fact' })
    fireEvent.change(input, { target: { value: 'Lead with the outcome.' } })
    fireEvent.click(m7.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(writes()[0]).toEqual({ url: '/api/bots/marketing/memory/7', method: 'PATCH', body: { fact: 'Lead with the outcome.' } }))
    const m8 = within(screen.getByTestId('memory-8'))
    fireEvent.click(m8.getByRole('button', { name: 'Delete fact' }))
    fireEvent.click(m8.getByRole('button', { name: 'Forget' }))
    await waitFor(() => expect(screen.queryByTestId('memory-8')).toBeNull())
    expect(writes()[1]).toEqual({ url: '/api/bots/marketing/memory/8', method: 'DELETE', body: undefined })
  })
})

describe('live team grid', () => {
  it('renders a tile per thread, needs-you first, with status, model, excerpt, cost and decisions', async () => {
    stubFetch(fixtureRoutesP2())
    home()
    const grid = await screen.findByTestId('team-grid')
    await within(grid).findByTestId('team-tile-9102')
    const tiles = within(grid).getAllByRole('link')
    expect(tiles.map(t => t.getAttribute('href'))).toEqual(['/tasks/9102', '/tasks/9104', '/tasks/9103', '/tasks/9101'])
    const t = within(screen.getByTestId('team-tile-9103'))
    expect(t.getByTestId('tile-status').textContent).toBe('Running')
    expect(t.getByText('Sonnet')).toBeTruthy()
    expect(t.getByTestId('tile-excerpt').textContent).toMatch(/customer story/)
    expect(t.getByText('2m ago')).toBeTruthy()
    expect(t.getByText('$0.41')).toBeTruthy()
    expect(t.getByText('1 decision')).toBeTruthy()
    expect(within(screen.getByTestId('team-tile-9104')).getByTestId('tile-status').textContent).toBe('Asked for input')
    expect(within(screen.getByTestId('team-tile-9102')).getByTestId('tile-status').textContent).toBe('Waiting on you')
  })

  it('polls team/live every 5s while visible and pauses while hidden', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    stubFetch(fixtureRoutesP2())
    home()
    await screen.findByTestId('team-tile-9103')
    const polls = () => calls.filter(c => c.url === '/api/bots/marketing/team/live').length
    expect(polls()).toBe(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(polls()).toBe(2)
    const vis = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
    await act(async () => { await vi.advanceTimersByTimeAsync(15000) })
    expect(polls()).toBe(2)
    vis.mockReturnValue('visible')
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
    await waitFor(() => expect(polls()).toBe(3))
  })

  it('empty state explains that the bot spawns these', async () => {
    stubFetch(fixtureRoutesP2({ emptyTeam: true }))
    home()
    expect((await screen.findByTestId('team-empty')).textContent).toMatch(/Marketing needs work done it spawns a thread/)
  })

  it('sortTeam puts waiting_you, asked_input, stalled ahead of running and done', () => {
    expect(sortTeam(TEAM_LIVE).map(t => t.status)).toEqual(['waiting_you', 'asked_input', 'running', 'done'])
  })
})

describe('decided for you', () => {
  it('lists each automatic decision with its why and a task link; chips filter', async () => {
    stubFetch(fixtureRoutesP2())
    home()
    const feed = within(await screen.findByTestId('decided-feed'))
    await feed.findAllByTestId('decided-event')
    expect(feed.getAllByTestId('decided-event')).toHaveLength(4)
    expect(feed.getByText(/The weekly plan ranks outcome-led copy first/)).toBeTruthy()
    expect(feed.getAllByRole('link', { name: '#9104' })[0].getAttribute('href')).toBe('/tasks/9104')
    fireEvent.click(feed.getByRole('button', { name: 'Answers' }))
    expect(feed.getAllByTestId('decided-event').map(e => e.dataset.kind)).toEqual(['answer'])
    fireEvent.click(feed.getByRole('button', { name: 'New threads' }))
    expect(feed.getAllByTestId('decided-event').map(e => e.dataset.kind)).toEqual(['spawn'])
    expect(calls.find(c => c.url === '/api/bots/marketing/events')).toBeTruthy()
  })

  it('is hidden on a backend without the events route', async () => {
    stubFetch(fixtureRoutesP2(), path => (path === '/api/bots/marketing/events' ? json({ error: 'not_found' }, 404) : undefined))
    home()
    await screen.findByTestId('team-grid')
    await waitFor(() => expect(calls.some(c => c.url === '/api/bots/marketing/events')).toBe(true))
    await act(async () => { await new Promise(r => setTimeout(r, 10)) })
    expect(screen.queryByTestId('decided-feed')).toBeNull()
  })

  it('filterEvents groups evaluations with closes', () => {
    expect(filterEvents(EVENTS, 'evaluate').map(e => e.kind)).toEqual(['evaluate'])
    expect(filterEvents(EVENTS, 'all')).toHaveLength(4)
  })
})

/* Bot-thread mode, through the exact hook the task chat page spreads. */
function Thread({ task, messages = [] }: { task: string; messages?: { id: number; source?: string; author_task?: number | null }[] }) {
  const b = useBotThread(task)
  return (
    <div>
      {b.backdrop}
      {b.header}
      {b.panel}
      <BotBubbleMarks info={b.info} messages={messages} />
      {!b.hideChat && <p>chat body</p>}
    </div>
  )
}
function thread(task: string, messages?: { id: number; source?: string; author_task?: number | null }[]) {
  return render(<MemoryRouter><Thread task={task} messages={messages} /></MemoryRouter>)
}

describe('bot-thread mode', () => {
  it('home thread: bot band, sub-nav, tinted, and tabs swap the chat for bot sections', async () => {
    stubFetch(fixtureRoutesP2())
    const { container } = thread('3801')
    expect((await screen.findByTestId('bot-band-name')).textContent).toBe('Marketing')
    expect(container.querySelector('[data-bot-tint]')).not.toBeNull()
    expect(screen.getByRole('meter', { name: 'Spend this week' }).getAttribute('aria-valuetext')).toBe('$4.20 of $25.00')
    expect(screen.getByText('chat body')).toBeTruthy()
    const nav = within(screen.getByRole('navigation', { name: 'Bot thread' }))
    expect(nav.getAllByRole('button').map(b => b.textContent)).toEqual(['Chat', 'Team', 'Rounds', 'Plan', 'Charter'])

    fireEvent.click(nav.getByRole('button', { name: 'Team' }))
    expect(screen.queryByText('chat body')).toBeNull()
    await screen.findByTestId('team-tile-9103')
    fireEvent.click(nav.getByRole('button', { name: 'Plan' }))
    expect(await screen.findByTestId('plan-gantt')).toBeTruthy()
    expect(screen.getByTestId('arc-3')).toBeTruthy()
    fireEvent.click(nav.getByRole('button', { name: 'Charter' }))
    expect(await screen.findByRole('textbox', { name: 'Name' }).catch(() => null)).toBeNull()
    expect(await screen.findByTestId('rules-editor')).toBeTruthy()
    fireEvent.click(nav.getByRole('button', { name: 'Rounds' }))
    expect(await screen.findByRole('button', { name: /Run round now/ })).toBeTruthy()
    fireEvent.click(nav.getByRole('button', { name: 'Chat' }))
    expect(screen.getByText('chat body')).toBeTruthy()
  })

  it('home quick actions: run a round from the menu, pause, autonomy with rollback', async () => {
    stubFetch(fixtureRoutesP2(), (path, init) => {
      if (path === '/api/bots/marketing/rounds' && init?.method === 'POST') return json({ round: { ...MARKETING_DETAIL_P2.rounds[0], id: 14, state: 'running' } })
      if (path === '/api/bots/marketing/pause') return json({ bot: { ...MARKETING_P2, state: 'paused' } })
      if (init?.method === 'PATCH') return json({ error: 'Autonomy is locked while a sign-off is pending.' }, 422)
      return undefined
    })
    thread('3801')
    fireEvent.click(await screen.findByRole('button', { name: 'Run round' }))
    fireEvent.click(screen.getByRole('menuitem', { name: 'Run daily check' }))
    await waitFor(() => expect(writes()[0]).toEqual({ url: '/api/bots/marketing/rounds', method: 'POST', body: { kind: 'daily_check' } }))
    // Running a round jumps to the Rounds tab to watch it.
    await waitFor(() => expect(screen.getByTestId('bot-tab-rounds').getAttribute('aria-current')).toBe('page'))

    fireEvent.click(screen.getByRole('button', { name: 'Pause bot' }))
    await waitFor(() => expect(screen.getByTestId('bot-band-state').textContent).toBe('Paused'))

    const auto = within(screen.getAllByTestId('autonomy')[0])
    fireEvent.click(auto.getByRole('radio', { name: 'Ask' }))
    expect(await screen.findByText('Autonomy is locked while a sign-off is pending.')).toBeTruthy()
    expect(auto.getByRole('radio', { name: 'Auto' }).getAttribute('aria-checked')).toBe('true')
  })

  it('waiting pill lists links: needs_human threads and the plan awaiting sign-off', async () => {
    const bot = {
      ...MARKETING_P2, waiting_on_you: 3,
      waiting_items: [
        { kind: 'plan', round_id: 13, title: 'Plan awaiting your sign-off' },
        { kind: 'thread', task: 9104, title: 'Publish the launch post' },
        { kind: 'thread', task: 9102, title: '' },
        { kind: 'thread', task: 'x', title: 'malformed, dropped' },
      ],
    }
    stubFetch({ ...fixtureRoutesP2(), '/api/bots/by-task/3801': { bot, role: 'home' } })
    thread('3801')
    const pill = await screen.findByTestId('band-waiting')
    expect(pill.textContent).toBe('3 waiting on you')
    expect(pill.getAttribute('aria-expanded')).toBe('false')
    expect(screen.queryByTestId('band-waiting-list')).toBeNull()
    fireEvent.click(pill)
    // Opening the list does NOT switch tab.
    expect(screen.getByTestId('bot-tab-chat').getAttribute('aria-current')).toBe('page')
    const list = within(screen.getByTestId('band-waiting-list'))
    const links = list.getAllByRole('link')
    expect(links.map(a => a.getAttribute('href'))).toEqual(['/tasks/9104', '/tasks/9102'])
    expect(links[0].textContent).toContain('Publish the launch post')
    expect(links[1].textContent).toContain('Thread #9102')
    expect(list.queryByText('malformed, dropped')).toBeNull()
    // Escape closes; reopening and tapping the plan item goes to the Plan tab.
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByTestId('band-waiting-list')).toBeNull()
    fireEvent.click(pill)
    fireEvent.click(screen.getByTestId('waiting-plan'))
    expect(screen.queryByTestId('band-waiting-list')).toBeNull()
    await waitFor(() => expect(screen.getByTestId('bot-tab-plan').getAttribute('aria-current')).toBe('page'))
  })

  it('waiting pill on an older backend (no items) still opens the Plan tab', async () => {
    stubFetch(fixtureRoutesP2())
    thread('3801')
    const pill = await screen.findByTestId('band-waiting')
    expect(pill.getAttribute('aria-haspopup')).toBeNull()
    fireEvent.click(pill)
    expect(screen.queryByTestId('band-waiting-list')).toBeNull()
    await waitFor(() => expect(screen.getByTestId('bot-tab-plan').getAttribute('aria-current')).toBe('page'))
  })

  it('team thread: a slim Managed by banner linking to the bot, no sub-nav', async () => {
    stubFetch(fixtureRoutesP2())
    const { container } = thread('9103')
    const link = await screen.findByRole('link', { name: /Managed by Marketing bot/ })
    expect(link.getAttribute('href')).toBe('/bots/marketing')
    expect(screen.queryByRole('navigation', { name: 'Bot thread' })).toBeNull()
    expect(container.querySelector('[data-bot-tint]')).toBeNull()
    expect(screen.getByText('chat body')).toBeTruthy()
  })

  it.each([
    ['a 200 null (not a bot thread)', (p: string) => (p.startsWith('/api/bots/by-task/') ? json(null) : undefined)],
    ['a 404', (p: string) => (p.startsWith('/api/bots/by-task/') ? json({ error: 'not_found' }, 404) : undefined)],
    ['a 500', (p: string) => (p.startsWith('/api/bots/by-task/') ? json({}, 500) : undefined)],
    ['a malformed body', (p: string) => (p.startsWith('/api/bots/by-task/') ? json({ role: 'home' }) : undefined)],
    ['a network error', (p: string) => { if (p.startsWith('/api/bots/by-task/')) throw new TypeError('Failed to fetch'); return undefined }],
  ])('fails closed to a normal thread on %s', async (_n, h) => {
    stubFetch(fixtureRoutesP2(), h)
    const { container } = thread('3801')
    await waitFor(() => expect(calls.some(c => c.url === '/api/bots/by-task/3801')).toBe(true))
    await act(async () => { await new Promise(r => setTimeout(r, 10)) })
    expect(container.querySelector('[data-bot-band]')).toBeNull()
    expect(container.querySelector('[data-bot-banner]')).toBeNull()
    expect(screen.getByText('chat body')).toBeTruthy()
  })

  it('never asks by-task when the labs flag is off', async () => {
    stubFetch(fixtureRoutesP2({ labs: false }))
    thread('3801')
    await waitFor(() => expect(calls.some(c => c.url === '/api/labs')).toBe(true))
    await act(async () => { await new Promise(r => setTimeout(r, 10)) })
    expect(calls.some(c => c.url.startsWith('/api/bots'))).toBe(false)
    expect(screen.getByText('chat body')).toBeTruthy()
  })

  it("marks the bot's own posts as bot bubbles", async () => {
    stubFetch(fixtureRoutesP2())
    const { container } = thread('9103', [
      { id: 1 }, { id: 2, source: 'bot' }, { id: 3, author_task: 3801 }, { id: 4, author_task: 5 },
    ])
    await screen.findByRole('link', { name: /Managed by/ })
    const style = container.querySelector('style[data-bot-bubbles]')!
    expect(style.getAttribute('data-bot-bubbles')).toBe('2')
    expect(style.textContent).toContain('[data-mid="2"]')
    expect(style.textContent).toContain('[data-mid="3"]')
    expect(style.textContent).not.toContain('[data-mid="4"]')
    expect(style.textContent).toContain('Bot: Marketing')
  })

  it('botMessageIds is empty for a normal thread', () => {
    expect(botMessageIds(null, [{ id: 1, source: 'bot' }])).toEqual([])
  })
})

describe('house rules (phase 2)', () => {
  const comp = readdirSync(COMPONENTS).filter(f => /\.(ts|tsx)$/.test(f) && statSync(join(COMPONENTS, f)).isFile())

  it('components/bots never imports the fixtures', () => {
    for (const f of comp) expect(readFileSync(join(COMPONENTS, f), 'utf8'), f).not.toMatch(/fixtures/)
  })

  it('no em or en dashes in components/bots', () => {
    for (const f of comp) expect(readFileSync(join(COMPONENTS, f), 'utf8'), f).not.toMatch(new RegExp('[\\u2013\\u2014]'))
  })

  it('the task chat page only spreads the bot-thread hook', () => {
    const src = readFileSync(join(HERE, '../TaskChatPage.tsx'), 'utf8')
    expect(src).toMatch(/useBotThread\(taskNumber\)/)
    expect(src).not.toMatch(/pages\/bots\/fixtures/)
  })
})


describe('weekdays cadence', () => {
  it('round-trips and labels Mon to Fri', () => {
    expect(parseEvery('weekdays').mode).toBe('weekdays')
    expect(buildEvery(parseEvery('weekdays'))).toBe('weekdays')
    expect(everyLabel('weekdays')).toBe('Weekdays')
  })
})
