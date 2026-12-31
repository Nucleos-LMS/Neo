import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { BotHome } from './BotHome'
import { resetLabsCache } from './labs'
import {
  MARKETING_P2, PLAN_ROUND8, PLAN_ROUND8_MD, PLAN_ROUND8_PROSE, ROUND_PROMPT_BODY, ROUND_12, fixtureRoutesP21,
} from './fixtures'
import { PlanCard } from '../../components/bots/PlanCard'
import {
  botFences, dayLabel, fenceLabel, isRoundPrompt, promptKind, rangeLabel, rewriteBotMessages, stripBotFences,
} from '../../components/bots/planText'
import { BotThreadPanel, resetBotThreadCache } from '../../components/bots/BotThread'
import { RoundSheet } from './RoundSheet'
import type { BotByTask } from './types'

/* Bots Phase 2.1: the plan is the hero, and sign-off is real
 * (swarm3 COMMON.md section D). fetch is stubbed; nothing leaves the test. */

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

function card(plan: Parameters<typeof PlanCard>[0]['plan'], extra: Partial<Parameters<typeof PlanCard>[0]> = {}) {
  return render(
    <MemoryRouter>
      <PlanCard slug="marketing" plan={plan} tz="America/Los_Angeles" {...extra} />
    </MemoryRouter>,
  )
}

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  resetLabsCache()
  resetBotThreadCache()
})
afterEach(() => {
  vi.restoreAllMocks()
  localStorage.clear()
})

describe('plan text helpers', () => {
  it('labels ISO dates with the weekday, never hand-typed', () => {
    expect(dayLabel('2026-11-23')).toBe('Mon Nov 23')
    expect(dayLabel('2026-11-26')).toBe('Thu Nov 26')
    expect(dayLabel('2026-11-27', 'America/Los_Angeles')).toBe('Fri Nov 27')
    // A timestamp lands on the bot's local day: 06:00Z on the 27th is still the 26th in LA.
    expect(dayLabel('2026-11-27T06:00:00Z', 'America/Los_Angeles')).toBe('Thu Nov 26')
    expect(dayLabel(null)).toBe('')
    expect(dayLabel('not a date')).toBe('')
    expect(rangeLabel('2026-11-23', '2026-11-27')).toBe('Mon Nov 23 to Fri Nov 27')
  })
  it('finds, labels and strips bot-* fences', () => {
    const fences = botFences(PLAN_ROUND8_MD)
    expect(fences.map(f => f.lang)).toEqual(['bot-actions', 'bot-plan'])
    expect(fenceLabel(fences[0])).toBe('3 actions')
    expect(fenceLabel(fences[1])).toBe('Plan attached')
    const clean = stripBotFences(PLAN_ROUND8_MD)
    expect(clean).not.toMatch(/bot-actions|bot-plan|"op":"spawn"/)
    expect(clean).toMatch(/MEMORY UPDATES/)
    // An unterminated fence (a truncated reply) is still hidden.
    expect(stripBotFences('Hi\n\n```bot-actions\n[{"op":"spawn"')).toBe('Hi')
    // Ordinary code fences stay.
    expect(stripBotFences('```js\nx()\n```')).toMatch(/x\(\)/)
  })
  it('recognises the round prompt and its kind', () => {
    expect(isRoundPrompt(ROUND_PROMPT_BODY, 'Marketing')).toBe(true)
    expect(isRoundPrompt(ROUND_PROMPT_BODY, 'QA')).toBe(false)
    expect(isRoundPrompt('You are great, thanks')).toBe(false)
    expect(promptKind(ROUND_PROMPT_BODY)).toBe('weekly plan')
    expect(promptKind('You are QA, a standing Neo bot, woken by your team. DECISION ROUND.')).toBe('decision')
  })
})

describe('PlanCard', () => {
  it('renders the arc, dated items with weekday labels, threads with model chips and numbered asks', () => {
    card(PLAN_ROUND8)
    const c = screen.getByTestId('plan-card')
    expect(within(c).getByTestId('plan-status').textContent).toMatch(/Waiting for your sign-off/)
    expect(within(c).getByTestId('plan-arc-title').textContent).toBe('Training That Lasts')
    expect(within(c).getByText(/point-of-view series/)).toBeTruthy()
    expect(within(c).getByTestId('plan-window').textContent).toBe('Mon Nov 23 to Fri Nov 27')
    // Items sorted by date, each with a computed weekday label.
    const dates = within(c).getAllByTestId('plan-item-date').map(e => e.textContent)
    expect(dates).toEqual(['Mon Nov 23', 'Mon Nov 23', 'Thu Nov 26', 'Fri Nov 27'])
    expect(within(c).getAllByTestId('plan-item')[2].textContent).toMatch(/Pitch draft/)
    // Gantt: three phases, the week shaded, four milestones.
    expect(within(c).getByTestId('plan-gantt')).toBeTruthy()
    expect(c.querySelectorAll('[data-gantt-window]').length).toBeGreaterThan(0)
    expect(within(c).getAllByTestId('gantt-milestone')).toHaveLength(4)
    // Threads with model chips.
    const threads = within(c).getAllByTestId('plan-thread')
    expect(threads).toHaveLength(3)
    expect(threads.map(t => within(t).getByTestId('model-chip').textContent)).toEqual(['Haiku', 'Opus', 'Sonnet'])
    // Asks numbered 1..N.
    const asks = within(c).getAllByTestId('plan-ask')
    expect(asks).toHaveLength(5)
    asks.forEach((a, i) => expect(a.textContent?.startsWith(String(i + 1))).toBe(true))
    expect(within(c).getByRole('button', { name: /Approve and start/ })).toBeTruthy()
    expect(within(c).getByRole('button', { name: /Ask for changes/ })).toBeTruthy()
    // No em or en dashes anywhere in the rendered card.
    expect(c.textContent).not.toMatch(new RegExp('[\\u2013\\u2014]'))
  })

  it('Approve posts /approve and flips to Approved', async () => {
    const onApproved = vi.fn()
    stubFetch({}, (path, init) => {
      if (path === '/api/bots/marketing/rounds/8/approve' && init?.method === 'POST') {
        return json({ plan: { ...PLAN_ROUND8, status: 'approved' }, results: [{ ok: true }, { ok: true }, { ok: true }] })
      }
      return undefined
    })
    card(PLAN_ROUND8, { onApproved })
    fireEvent.click(screen.getByRole('button', { name: /Approve and start/ }))
    // Optimistic: the chip flips before the response lands.
    expect(screen.getByTestId('plan-status').textContent).toMatch(/^Approved/)
    await waitFor(() => expect(onApproved).toHaveBeenCalled())
    expect(writes()).toEqual([{ url: '/api/bots/marketing/rounds/8/approve', method: 'POST', body: {} }])
    expect(screen.getByTestId('plan-status').textContent).toMatch(/^Approved/)
    expect(screen.getByTestId('plan-notice').textContent).toMatch(/Started 3 threads/)
    expect(screen.queryByRole('button', { name: /Approve and start/ })).toBeNull()
  })

  it('a refused approval (409) rolls back and shows the sentence', async () => {
    stubFetch({}, (_path, init) => (init?.method === 'POST'
      ? json({ detail: 'That plan was already decided.' }, 409) : undefined))
    card(PLAN_ROUND8)
    fireEvent.click(screen.getByRole('button', { name: /Approve and start/ }))
    expect(await screen.findByRole('alert')).toHaveProperty('textContent', 'That plan was already decided.')
    expect(screen.getByTestId('plan-status').textContent).toMatch(/Waiting for your sign-off/)
  })

  it('Ask for changes opens a sheet and posts /changes with the note', async () => {
    const onChanged = vi.fn()
    stubFetch({}, (path, init) => (path === '/api/bots/marketing/rounds/8/changes' && init?.method === 'POST'
      ? json({ round_id: 9 }) : undefined))
    card(PLAN_ROUND8, { onChanged })
    fireEvent.click(screen.getByRole('button', { name: /Ask for changes/ }))
    const dlg = screen.getByRole('dialog')
    const send = within(dlg).getByRole('button', { name: /Send to the bot/ }) as HTMLButtonElement
    expect(send.disabled).toBe(true)
    fireEvent.change(within(dlg).getByLabelText('What should change?'), { target: { value: 'Skip the pitch draft this week.' } })
    expect(send.disabled).toBe(false)
    fireEvent.click(send)
    await waitFor(() => expect(onChanged).toHaveBeenCalled())
    expect(writes()).toEqual([{ url: '/api/bots/marketing/rounds/8/changes', method: 'POST', body: { note: 'Skip the pitch draft this week.' } }])
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.getByTestId('plan-status').textContent).toMatch(/Changes requested/)
    expect(screen.getByTestId('plan-notice').textContent).toMatch(/round #9/)
  })

  it('an over-long note cannot be sent', () => {
    card(PLAN_ROUND8)
    fireEvent.click(screen.getByRole('button', { name: /Ask for changes/ }))
    const dlg = screen.getByRole('dialog')
    fireEvent.change(within(dlg).getByLabelText('What should change?'), { target: { value: 'x'.repeat(2001) } })
    expect((within(dlg).getByRole('button', { name: /Send to the bot/ }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('empty state: no plan yet, and "Plan this week now" starts a weekly_plan round', async () => {
    const onChanged = vi.fn()
    stubFetch({}, (path, init) => (path === '/api/bots/marketing/rounds' && init?.method === 'POST'
      ? json({ round: { ...ROUND_12, id: 20, state: 'queued' } }) : undefined))
    card(null, { onChanged })
    expect(screen.getByTestId('plan-empty-state').textContent).toMatch(/No plan yet/)
    fireEvent.click(screen.getByRole('button', { name: /Plan this week now/ }))
    await waitFor(() => expect(onChanged).toHaveBeenCalled())
    expect(writes()).toEqual([{ url: '/api/bots/marketing/rounds', method: 'POST', body: { kind: 'weekly_plan' } }])
  })

  it('without items or phases, falls back to the markdown with bot-* fences hidden', () => {
    card(PLAN_ROUND8_PROSE)
    const md = screen.getByTestId('plan-markdown')
    expect(md.textContent).toMatch(/SIGN-OFF CARD/)
    expect(md.textContent).not.toMatch(/bot-actions|bot-plan|"op"/)
    expect(screen.queryByTestId('plan-gantt')).toBeNull()
    expect(screen.getByRole('button', { name: /Approve and start/ })).toBeTruthy()
  })

  it('an older backend (no plan field) shows the latest round, fences hidden, no buttons', async () => {
    stubFetch({ '/api/bots/marketing/rounds/8': { round: { ...ROUND_12, id: 8, output_md: PLAN_ROUND8_MD } } })
    card(undefined, { latestRoundId: 8 })
    const md = await screen.findByTestId('plan-markdown')
    expect(md.textContent).toMatch(/STATE OF PLAY/)
    expect(md.textContent).not.toMatch(/bot-actions|"op"/)
    expect(screen.queryByRole('button', { name: /Approve/ })).toBeNull()
  })
})

describe('bot page with a plan', () => {
  it('the plan card sits under the header, above the Run round card', async () => {
    stubFetch(fixtureRoutesP21({ labs: true }))
    home()
    const planCard = await screen.findByTestId('plan-card')
    const run = screen.getByRole('region', { name: 'Run a round' })
    expect(planCard.compareDocumentPosition(run) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'Campaign arc' })).toBeNull()
  })

  it('the "waiting on you" chip scrolls to and focuses the plan card', async () => {
    const scroll = vi.fn()
    Element.prototype.scrollIntoView = scroll
    stubFetch(fixtureRoutesP21({ labs: true }))
    home()
    const chip = await screen.findByTestId('waiting-chip')
    fireEvent.click(chip)
    expect(scroll).toHaveBeenCalled()
    expect(document.activeElement).toBe(screen.getByTestId('plan-card'))
  })

  it('without a plan the chip is plain and the empty state shows', async () => {
    stubFetch(fixtureRoutesP21({ labs: true, plan: null }))
    home()
    expect(await screen.findByTestId('plan-empty-state')).toBeTruthy()
    expect(screen.queryByTestId('waiting-chip')).toBeNull()
  })

  it('the round sheet hides bot-* fences', async () => {
    stubFetch({ '/api/bots/marketing/rounds/8': { round: { ...ROUND_12, id: 8, output_md: PLAN_ROUND8_MD } } })
    render(<RoundSheet slug="marketing" roundId={8} onClose={() => {}} />)
    const out = await screen.findByTestId('round-output')
    expect(out.textContent).toMatch(/SIGN-OFF CARD/)
    expect(out.textContent).not.toMatch(/bot-actions|bot-plan|"op"/)
  })

  it('the bot thread Plan tab is the plan card', async () => {
    stubFetch(fixtureRoutesP21({ labs: true }))
    render(<MemoryRouter><BotThreadPanel slug="marketing" tab="plan" /></MemoryRouter>)
    const c = await screen.findByTestId('plan-card')
    expect(within(c).getByTestId('plan-arc-title').textContent).toBe('Training That Lasts')
  })
})

describe('bot-thread chat', () => {
  const info: BotByTask = { bot: MARKETING_P2, role: 'home' }
  const msgs = [
    { id: 1, kind: 'message', is_owner: true, body: ROUND_PROMPT_BODY },
    { id: 2, kind: 'message', body: PLAN_ROUND8_MD },
    { id: 3, kind: 'message', body: 'Plain reply.' },
  ]

  it('collapses the round prompt to a chip, and expands it on request', () => {
    const out = rewriteBotMessages(info, msgs)
    expect(out[0].body).toBe('[Round prompt (weekly plan), tap to view](#bot-round-prompt-1)')
    const open = rewriteBotMessages(info, msgs, new Set(['1']))
    expect(open[0].body.startsWith('[Hide round prompt](#bot-round-prompt-1)')).toBe(true)
    expect(open[0].body).toContain('THIS ROUND: weekly_plan')
  })

  it('turns bot-* fences in replies into small chips and leaves other messages alone', () => {
    const out = rewriteBotMessages(info, msgs)
    expect(out[1].body).toContain('`3 actions`')
    expect(out[1].body).toContain('`3 actions` `Plan attached`')
    expect(out[1].body).not.toMatch(/"op":"spawn"/)
    expect(out[2]).toBe(msgs[2])
    // No bot: the very same array.
    expect(rewriteBotMessages(null, msgs)).toBe(msgs)
  })

  it('tapping the chip toggles the prompt open in place', async () => {
    const { useBotThread } = await import('../../components/bots/BotThread')
    const { Markdown } = await import('../../components/Markdown')
    stubFetch({ '/api/labs': { labs_bots: true }, '/api/bots/by-task/3801': info })
    function Harness() {
      const bot = useBotThread(3801)
      return <div>{bot.rewrite(msgs).map(m => <div key={m.id} data-mid={m.id}><Markdown text={m.body} /></div>)}</div>
    }
    render(<MemoryRouter><Harness /></MemoryRouter>)
    const chip = await screen.findByRole('link', { name: /Round prompt \(weekly plan\), tap to view/ })
    await waitFor(() => expect(calls.some(c => c.url === '/api/bots/by-task/3801')).toBe(true))
    // Wait for the bot lookup to settle before the click handler exists.
    await act(async () => { await Promise.resolve() })
    fireEvent.click(chip)
    expect(await screen.findByRole('link', { name: 'Hide round prompt' })).toBeTruthy()
    expect(screen.getByText(/THIS ROUND: weekly_plan/)).toBeTruthy()
  })
})
