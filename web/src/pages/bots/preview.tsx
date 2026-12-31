// PREVIEW ONLY (not in the product build: nothing imports this file and
// index.html never loads it). Serve with `npx vite --port 5198` and open
// /app/src/pages/bots/preview.html?path=/bots (or /bots/marketing; add
// &round=12 to open the round sheet, &live=1 for a running round, &p1=1 for
// a Phase 1 backend; &plan=none|prose|legacy for the plan card's other states). Bot-thread mode: ?path=/tasks/4201 (home) or
// &role=team (&waiting=none for a bare-count pill). fetch is stubbed here: the Bots routes with the typed
// fixtures, the open task with a small thread, every other /api a 404 (the
// app's own fail-closed paths), so no session or backend is needed.
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import '../../styles/index.css'
import { initTheme } from '../../lib/theme'
import { TabsProvider } from '../../lib/tabs'
import { TaskChatPage } from '../TaskChatPage'
import {
  fixtureRoutes, fixtureRoutesP21, MARKETING_P2, PLAN_ROUND8_MD, PLAN_ROUND8_PROSE, ROUND_PROMPT_BODY,
} from './fixtures'
import { BotsRoster } from './BotsRoster'
import { BotHome } from './BotHome'

const q = new URLSearchParams(location.search)
// The band's "N waiting on you" pill lists these (&waiting=none: an older
// backend with a bare count, where the pill just opens the Plan tab).
const MARKETING_WAITING = {
  ...MARKETING_P2, waiting_on_you: 3,
  waiting_items: [
    { kind: 'plan' as const, round_id: 12, title: 'Plan awaiting your sign-off' },
    { kind: 'thread' as const, task: 9104, title: 'Publish the launch post' },
    { kind: 'thread' as const, task: 9102, title: 'Confirm the webinar date' },
  ],
}
function p21Routes(): Record<string, unknown> {
  const mode = q.get('plan')
  const r = fixtureRoutesP21({ labs: true, plan: mode === 'none' ? null : mode === 'prose' ? PLAN_ROUND8_PROSE : undefined })
  if (q.get('empty') === '1') r['/api/bots/marketing/team/live'] = { team: [] }
  if (mode === 'legacy') {
    const { plan: _drop, ...rest } = r['/api/bots/marketing'] as Record<string, unknown>
    void _drop
    r['/api/bots/marketing'] = rest
    r['/api/bots/marketing/rounds/12'] = { round: { ...(r['/api/bots/marketing/rounds/12'] as { round: object }).round, output_md: PLAN_ROUND8_MD } }
  }
  return r
}
const routes: Record<string, unknown> = q.get('p1') === '1'
  ? fixtureRoutes({ labs: true, live: q.get('live') === '1' })
  : { ...p21Routes(),
      '/api/bots/by-task/4201': { bot: q.get('waiting') === 'none' ? MARKETING_P2 : MARKETING_WAITING, role: q.get('role') === 'team' ? 'team' : 'home' } }
const now = Math.floor(Date.now() / 1000)
const team = q.get('role') === 'team'
const THREAD = {
  task: { task_number: 4201, title: team ? 'December newsletter draft' : 'Marketing bot home', status: 'active', model: 'claude-sonnet-5-5' },
  messages: team ? [
    { id: 1, kind: 'message', source: 'bot', body: 'Draft the December newsletter, under 300 words, with a marked placeholder for the customer quote.', created_at: now - 3600 },
    { id: 2, kind: 'message', source: 'echo', body: 'Draft ready. Should the opener lead with the outcome or with the webinar date?', created_at: now - 1800 },
    { id: 3, kind: 'message', source: 'bot', body: 'Lead with the outcome. The date is already in the subhead, and the weekly plan ranks outcome-led copy first.', created_at: now - 1700 },
    { id: 4, kind: 'message', source: 'echo', body: 'Done. The opener now leads with the outcome; the quote placeholder is marked.', created_at: now - 1500 },
  ] : [
    { id: 1, kind: 'message', is_owner: true, source: 'web', body: ROUND_PROMPT_BODY, created_at: now - 7200 },
    { id: 2, kind: 'message', source: 'echo', body: PLAN_ROUND8_MD, created_at: now - 7000 },
  ],
  last_id: team ? 4 : 2,
  is_live: false,
}
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
const realFetch = window.fetch.bind(window)
window.fetch = async (input, init) => {
  const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
  const path = new URL(url, location.origin).pathname
  if (path === '/api/labs' || path.startsWith('/api/bots')) {
    const body = routes[path]
    return body ? json(body) : json({ error: 'not_found' }, 404)
  }
  if (path === '/api/tasks/4201') return json(THREAD)
  if (path === '/api/tasks/4201/messages') return json({ messages: [], last_id: THREAD.last_id })
  if (path.startsWith('/api/')) return json({ error: 'not_found' }, 404)
  return realFetch(input, init)
}
localStorage.setItem('echo:onboarding-tour:v1', '1')
initTheme()

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <MemoryRouter initialEntries={[q.get('path') ?? '/bots']}>
      <TabsProvider>
        <Routes>
          <Route path="/bots" element={<BotsRoster />} />
          <Route path="/bots/:slug" element={<BotHome />} />
          <Route path="/tasks/:taskNumber" element={<TaskChatPage />} />
        </Routes>
      </TabsProvider>
    </MemoryRouter>
  </StrictMode>,
)

const round = q.get('round')
if (round) {
  // Open the sheet once the rounds list has rendered.
  const t = setInterval(() => {
    const b = document.querySelector<HTMLButtonElement>(`[data-testid="round-${round}"]`)
    if (b) { clearInterval(t); b.click() }
  }, 100)
}
