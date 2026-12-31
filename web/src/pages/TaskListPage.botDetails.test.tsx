import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { TaskListPage, fmtShort } from './TaskListPage'
import { resetLabsCache } from './bots/labs'
import { groupWorkers, workerTone, MAX_DOTS, lastRunText } from './bots/BotRowBadge'
import { resetThinTaskListSync } from '../lib/thinTaskList'

/* Avery: "I wanna see bots indicated as such and maybe showing a
 * few key bot details. Like red, green or other color dots to indicate number
 * of workers and status, which collapses into x Num if it starts to get too
 * long ... And also an option to toggle on thin mode where each thread line
 * in the tasks list is like only as tall as a Gmail email in the list view." */

const TASKS = [
  { task_number: 42, title: 'Marketing bot home', summary: 'Weekly plan posted', status: 'done', last_active_at: '2026-11-30T20:00:00Z' },
  { task_number: 43, title: 'LinkedIn drafts', status: 'done', last_active_at: '2026-11-30T19:00:00Z' },
  { task_number: 44, title: 'Unrelated thread', status: 'done', last_active_at: '2026-11-30T18:00:00Z' },
]

const w = (task: number, status: string) => ({ task, status })

function stubFetch(opts: { workers: { task: number; status: string }[]; thinSetting?: boolean }) {
  const patches: unknown[] = []
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    if (url.includes('/api/labs')) return new Response(JSON.stringify({ labs_bots: true }))
    if (url.includes('/api/bots/task-index')) {
      return new Response(JSON.stringify({ tasks: {
        '42': { slug: 'marketing', name: 'Marketing', role: 'home', state: 'active',
                workers: opts.workers,
                last_run: { kind: 'weekly_plan', state: 'failed', at: '2026-11-30T19:00:00Z' } },
        '43': { slug: 'marketing', name: 'Marketing', role: 'team', state: 'active', status: 'stalled' },
      } }))
    }
    if (/\/api\/settings(\?|$)/.test(url)) {
      if (init?.method === 'PATCH') {
        patches.push(JSON.parse(String(init.body)))
        return new Response(JSON.stringify({ ok: true, settings: {} }))
      }
      return new Response(JSON.stringify({ settings: opts.thinSetting === undefined ? {} : { task_list_thin: opts.thinSetting } }))
    }
    if (/\/api\/tasks(\?|$)/.test(url)) return new Response(JSON.stringify({ tasks: TASKS }))
    if (/\/api\/me(\?|$)/.test(url)) return new Response(JSON.stringify({ email: 'a@example.com', name: 'A' }))
    return new Response('[]')
  })
  return patches
}

beforeEach(() => {
  localStorage.setItem('echo:onboarding-tour:v1', '1')
  resetLabsCache()
  resetThinTaskListSync()
})
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

const renderList = () => render(<MemoryRouter><TaskListPage /></MemoryRouter>)

describe('worker status vocabulary', () => {
  it('maps backend TeamStatus onto the Team grid palette', () => {
    expect(workerTone('running')).toBe('blue')
    expect(workerTone('asked_input')).toBe('amber')
    expect(workerTone('waiting_you')).toBe('amber')
    expect(workerTone('stalled')).toBe('red')
    expect(workerTone('idle')).toBe('grey')
    expect(workerTone('done')).toBe('green')
    expect(workerTone(undefined)).toBe('grey')
  })

  it('groups needs-attention colours first', () => {
    expect(groupWorkers([w(1, 'done'), w(2, 'running'), w(3, 'stalled'), w(4, 'running')]))
      .toEqual([{ tone: 'red', n: 1 }, { tone: 'blue', n: 2 }, { tone: 'green', n: 1 }])
  })

  it('last run reads as words, failures included', () => {
    expect(lastRunText({ slug: 's', name: 'S', role: 'home', last_run: { kind: 'weekly_plan', state: 'failed', at: null } }))
      .toBe('Last weekly plan failed')
    expect(lastRunText({ slug: 's', name: 'S', role: 'home', last_run: { kind: 'daily_work', state: 'running', at: null } }))
      .toBe('Running daily work')
    expect(lastRunText({ slug: 's', name: 'S', role: 'home', last_run: null })).toBe('')
  })
})

describe('bot rows on the task list', () => {
  it('a home row shows the BOT pill, role, one dot per worker and the last run', async () => {
    stubFetch({ workers: [w(43, 'stalled'), w(45, 'running'), w(46, 'done')] })
    renderList()
    const dots = await screen.findByRole('img', { name: '3 workers: 1 stalled, 1 running, 1 done' })
    expect(dots.getAttribute('data-worker-dots')).toBe('dots')
    expect([...dots.querySelectorAll('[data-tone]')].map(d => d.getAttribute('data-tone')))
      .toEqual(['red', 'blue', 'green'])
    const home = document.querySelector('[data-bot-badge="home"]')!
    expect(home.querySelector('[data-bot-role]')!.textContent).toBe('home')
    expect(home.querySelector('[data-bot-last-run]')!.textContent).toMatch(/^Last weekly plan failed/)
    // the worker thread is marked as a worker, with its own status dot
    const team = document.querySelector('[data-bot-badge="team"]')!
    expect(team.querySelector('[data-bot-role]')!.textContent).toBe('worker')
    expect(team.querySelector('[aria-label="worker stalled"]')).toBeTruthy()
    // the unrelated thread is not a bot
    expect(document.querySelectorAll('[data-bot-badge]').length).toBe(2)
  })

  it(`more than ${MAX_DOTS} workers collapse into a count per colour`, async () => {
    const many = [
      ...Array.from({ length: 9 }, (_, i) => w(100 + i, 'running')),
      ...Array.from({ length: 3 }, (_, i) => w(200 + i, 'stalled')),
      w(300, 'asked_input'),
    ]
    stubFetch({ workers: many })
    renderList()
    const dots = await screen.findByRole('img', { name: '13 workers: 3 stalled, 1 waiting, 9 running' })
    expect(dots.getAttribute('data-worker-dots')).toBe('grouped')
    const groups = [...dots.querySelectorAll('[data-tone]')]
    expect(groups.map(g => [g.getAttribute('data-tone'), g.textContent])).toEqual(
      [['red', '3'], ['amber', '1'], ['blue', '9']])
  })

  it(`exactly ${MAX_DOTS} workers still render as individual dots`, async () => {
    stubFetch({ workers: Array.from({ length: MAX_DOTS }, (_, i) => w(100 + i, 'running')) })
    renderList()
    const dots = await screen.findByRole('img', { name: `${MAX_DOTS} workers: ${MAX_DOTS} running` })
    expect(dots.getAttribute('data-worker-dots')).toBe('dots')
    expect(dots.querySelectorAll('[data-tone]').length).toBe(MAX_DOTS)
  })
})

describe('thin mode', () => {
  it('toggles to one-line rows, persists to settings and localStorage', async () => {
    const patches = stubFetch({ workers: [w(43, 'running')], thinSetting: false })
    renderList()
    await screen.findByText('Unrelated thread')
    expect(document.querySelector('[data-thin-row]')).toBeNull()
    const toggle = screen.getByRole('button', { name: 'Thin rows' })
    expect(toggle.getAttribute('aria-pressed')).toBe('false')
    fireEvent.click(toggle)
    await waitFor(() => expect(document.querySelectorAll('[data-thin-row]').length).toBe(3))
    expect(toggle.getAttribute('aria-pressed')).toBe('true')
    const row = document.querySelector('[data-thin-row]')!
    expect(row.className).toMatch(/\bh-10\b/)
    // thin rows keep the bot pill and the dots, drop the wordy details
    expect(document.querySelector('[data-bot-badge="home"] [data-worker-dots]')).toBeTruthy()
    expect(document.querySelector('[data-bot-role]')).toBeNull()
    expect(localStorage.getItem('echo-task-thin')).toBe('1')
    await waitFor(() => expect(patches).toContainEqual({ task_list_thin: true }))
  })

  it('the server preference wins on load (follows the person across devices)', async () => {
    stubFetch({ workers: [], thinSetting: true })
    renderList()
    await waitFor(() => expect(document.querySelectorAll('[data-thin-row]').length).toBe(3))
    expect(localStorage.getItem('echo-task-thin')).toBe('1')
  })

  it('falls back to localStorage when the server says nothing', async () => {
    localStorage.setItem('echo-task-thin', '1')
    stubFetch({ workers: [] })
    renderList()
    await waitFor(() => expect(document.querySelectorAll('[data-thin-row]').length).toBe(3))
  })
})

describe('fmtShort', () => {
  it('today is a clock time, earlier this year a month-day', () => {
    const now = new Date()
    expect(fmtShort(now.toISOString())).toMatch(/\d:\d\d/)
    const earlier = new Date(now.getFullYear(), 0, 1, 12).getTime() / 1000
    if (new Date().getMonth() > 0) expect(fmtShort(earlier)).toMatch(/Jan/)
    expect(fmtShort(null)).toBe('')
    expect(fmtShort('garbage')).toBe('')
  })
})
