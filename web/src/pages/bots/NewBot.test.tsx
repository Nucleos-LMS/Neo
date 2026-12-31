import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { NewBot } from './NewBot'
import { BotsRoster } from './BotsRoster'
import type { BotDraft } from './types'

const DRAFT: BotDraft = {
  name: 'Competitor Watch',
  job: 'Track what competitors ship.',
  persona: 'A sharp analyst.',
  rules: ['Cite a source.'],
  weekly_cap_usd: 10,
  autonomy: 'ask',
  rhythms: [{ kind: 'weekly_plan', every: 'week:MON', at: '08:00', model: 'sonnet', signoff: true }],
}

let calls: { path: string; method: string; body?: any }[] = []
const drafts = () => calls.filter(c => c.path === '/api/bots/draft')

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function stub(handler: (path: string, method: string, body: any) => Response) {
  calls = []
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.pathname : input.url
    const path = url.replace(/^https?:\/\/[^/]+/, '').split('?')[0]
    const method = init?.method ?? 'GET'
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    calls.push({ path, method, body })
    return handler(path, method, body)
  })
}

function at(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/bots" element={<BotsRoster />} />
        <Route path="/bots/new" element={<NewBot />} />
        <Route path="/bots/:slug" element={<p>bot page</p>} />
      </Routes>
    </MemoryRouter>,
  )
}

beforeEach(() => { localStorage.setItem('echo:onboarding-tour:v1', '1') })
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

describe('Create bot wizard', () => {
  it('roster has a Create bot button that opens the wizard', async () => {
    stub(path => path === '/api/bots' ? json({ bots: [] }) : json({ error: 'not_found' }, 404))
    at('/bots')
    fireEvent.click(await screen.findByTestId('create-bot'))
    expect(await screen.findByText(/What job should it own/)).toBeTruthy()
  })

  it('chat drafts the bot, refines it, and Create posts the edited draft', async () => {
    stub((path, method, body) => {
      if (path === '/api/bots/draft') {
        const n = body.messages.length
        return json(n === 1
          ? { reply: 'Which competitors?', ready: false, draft: DRAFT, ai: true }
          : { reply: 'Done. Tap Create bot.', ready: true, draft: { ...DRAFT, rules: ['Cite a source.', 'Acme and Globex only.'] }, ai: true })
      }
      if (path === '/api/bots' && method === 'POST') return json({ bot: { slug: 'competitor_watch' } }, 201)
      return json({ error: 'not_found' }, 404)
    })
    at('/bots/new')
    const box = screen.getByLabelText('Message')
    fireEvent.change(box, { target: { value: 'watch competitors' } })
    fireEvent.click(screen.getByLabelText('Send'))
    expect(await screen.findByText('Which competitors?')).toBeTruthy()
    expect((screen.getByTestId('draft-name') as HTMLInputElement).value).toBe('Competitor Watch')
    // the greeting is not sent as conversation
    expect(drafts()[0].body.messages).toEqual([{ role: 'user', text: 'watch competitors' }])
    expect(drafts()[0].body.draft).toBeNull()

    fireEvent.change(screen.getByLabelText('Message'), { target: { value: 'Acme and Globex' } })
    fireEvent.keyDown(screen.getByLabelText('Message'), { key: 'Enter' })
    expect(await screen.findByText('Done. Tap Create bot.')).toBeTruthy()
    // the second turn carries the conversation (with Neo's reply) and the current draft
    expect(drafts()[1].body.messages.map((m: { role: string }) => m.role)).toEqual(['user', 'neo', 'user'])
    expect(drafts()[1].body.draft.name).toBe('Competitor Watch')

    // a hand edit wins and is what gets created
    fireEvent.change(screen.getByTestId('draft-name'), { target: { value: 'Rival Radar' } })
    fireEvent.click(screen.getByText('Create bot'))
    expect(await screen.findByText('bot page')).toBeTruthy()
    const create = calls.find(c => c.path === '/api/bots' && c.method === 'POST')!
    expect(create.body.name).toBe('Rival Radar')
    expect(create.body.rules).toEqual(['Cite a source.', 'Acme and Globex only.'])
  })

  it('shows the server sentence when create is refused', async () => {
    stub(path => path === '/api/bots'
      ? json({ error: 'You already have a bot called Marketing. Pick another name.' }, 422)
      : json({ error: 'not_found' }, 404))
    at('/bots/new')
    fireEvent.click(screen.getByText('Skip the chat and fill it in yourself'))
    fireEvent.change(screen.getByTestId('draft-name'), { target: { value: 'Marketing' } })
    fireEvent.change(screen.getByTestId('draft-job'), { target: { value: 'x' } })
    fireEvent.click(screen.getByText('Create bot'))
    expect(await screen.findByRole('alert')).toBeTruthy()
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('already have a bot called Marketing'))
  })
})
