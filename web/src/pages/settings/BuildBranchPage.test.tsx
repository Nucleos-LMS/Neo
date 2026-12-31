import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen, within, fireEvent } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

/* Static import on purpose — see FilesPage.a11y.test.tsx: a dynamic import
 * pays the transform cost inside the test's own timeout. */
import { BuildBranchPage } from './BuildBranchPage'

/* The promotion page, rendered from a fixture of the endpoint's JSON
 * (a design handoff): the links must be present and
 * correct, Stop must exist only while `running`, and the steps must render
 * in ledger order with the refusal's reason UNTRUNCATED — the truncated
 * card is the thing this page exists to replace.
 */

const BRANCH = 'selfmod/promotion-page-2026-11-02'
const RUN_URL = 'https://github.com/o/r/actions/runs/1001'

// Long enough that any truncation between fixture and DOM would show.
const LONG_REASON =
  '1 test(s) fail on this branch that pass on the deploy branch, and fail again when re-run:\n'
  + Array.from({ length: 40 }, (_, i) => `  neo/web/tests/test_thing.py::test_case_${i}`).join('\n')

function fixture(overrides: Record<string, unknown> = {}) {
  return {
    branch: BRANCH,
    deploy_branch: 'unify/identity-vault-p0',
    title: 'Promotion page',
    origin_task: 3051,
    task_number: 3533,
    running: false,
    pending: {
      branch: BRANCH,
      sha: 'a'.repeat(40),
      commits: [
        { sha: '1'.repeat(40), subject: 'Grow the healthz pin', authorized_by: true },
        { sha: '2'.repeat(40), subject: 'Add the latency block', authorized_by: true },
      ],
      approved: false,
      behind: 0,
      fast_forward: true,
      task_number: 3533,
      files: [
        { status: 'M', path: 'neo/web/app.py' },
        { status: 'A', path: 'neo/web/tests/test_new.py' },
      ],
      authorized_by_emails: ['alex@example.com'],
    },
    events: [
      { event: 'approved', ts: 100, branch: BRANCH, approver: 'alex@example.com' },
      { event: 'github_gate_wait', ts: 110, branch: BRANCH, contexts: ['neo-gate/web'] },
      { event: 'github_gate_red', ts: 115, branch: BRANCH,
        failed: ['neo/web/tests/test_thing.py::test_case_0'] },
      { event: 'refused', ts: 120, branch: BRANCH, reason: LONG_REASON },
    ],
    attempts: [
      { id: 7, branch: BRANCH, sha: 'a'.repeat(12), approver: 'alex@example.com',
        status: 'refused', detail: LONG_REASON, prev_deploy_sha: null,
        created_at: 1762000000, decided_at: 1762000300 },
    ],
    github: {
      sha: 'a'.repeat(40),
      state: 'failure',
      statuses: [
        { context: 'neo-gate/web', state: 'failure', target_url: RUN_URL,
          description: '2 failed' },
        { context: 'neo-gate/core', state: 'success',
          target_url: 'https://github.com/o/r/actions/runs/1002', description: null },
      ],
    },
    now: 1762000400,
    ...overrides,
  }
}

let stopCalls: string[]

function stubFetch(payload: unknown) {
  stopCalls = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      let body: unknown = {}
      if (url.includes('/selfmod/stop/')) {
        stopCalls.push(`${init?.method} ${url}`)
        body = { ok: true, stage: 'cancelling_tests' }
      } else if (url.includes('/selfmod/branch/')) {
        body = payload
      }
      return new Response(JSON.stringify(body), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      })
    }),
  )
}

function renderPage() {
  // The real route is `build/*` because the branch name contains slashes;
  // rendering through the same splat proves useParams()['*'] reassembles it.
  return render(
    <MemoryRouter initialEntries={[`/settings/build/${BRANCH}`]}>
      <Routes>
        <Route path="/settings/build/*" element={<BuildBranchPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('BuildBranchPage', () => {
  beforeEach(() => vi.unstubAllGlobals())

  it('shows the card title and both thread links, clickable and correct', async () => {
    stubFetch(fixture())
    renderPage()
    expect(await screen.findByText('Promotion page')).toBeInTheDocument()
    const origin = screen.getByRole('link', { name: 'Asked in #3051' })
    expect(origin).toHaveAttribute('href', '/tasks/3051')
    const build = screen.getByRole('link', { name: 'Build thread #3533' })
    expect(build).toHaveAttribute('href', '/tasks/3533')
    // The branch itself is on the page, as is who asked.
    expect(screen.getByText(BRANCH)).toBeInTheDocument()
    expect(screen.getByText(/asked by alex@example\.com/)).toBeInTheDocument()
  })

  it('renders the steps in ledger order and the refusal reason in full', async () => {
    stubFetch(fixture())
    renderPage()
    const steps = await screen.findByTestId('promotion-steps')
    const texts = within(steps).getAllByRole('listitem').map(li => li.textContent ?? '')
    const order = ['Approved', 'waiting on GitHub', 'Gate red', 'Refused']
    const idx = order.map(label => texts.findIndex(t => t.includes(label)))
    expect(idx.every(i => i >= 0)).toBe(true)
    expect([...idx].sort((a, b) => a - b)).toEqual(idx) // already in order
    // The reason text survives whole — all 40 test names, not an ellipsis.
    expect(texts.find(t => t.includes('Refused'))).toContain('test_case_39')
  })

  it('links the red gate leg to its GitHub run and names the failing tests', async () => {
    stubFetch(fixture())
    renderPage()
    await screen.findByText('Promotion page')
    const runLinks = screen.getAllByRole('link', { name: /View the run/ })
    expect(runLinks[0]).toHaveAttribute('href', RUN_URL)
    expect(screen.getByText('Failing tests')).toBeInTheDocument()
    // Files section, with the status words.
    expect(screen.getByText('neo/web/app.py')).toBeInTheDocument()
    expect(screen.getByText('added')).toBeInTheDocument()
  })

  it('offers Stop only while the engine is running, and shows the stage it returns', async () => {
    stubFetch(fixture())
    const { unmount } = renderPage()
    await screen.findByText('Promotion page')
    expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument()
    unmount()

    stubFetch(fixture({ running: true }))
    renderPage()
    await screen.findByText('Promotion page')
    const stop = await screen.findByRole('button', { name: 'Stop' })
    fireEvent.click(stop)
    // The server said it is cancelling the GitHub runs; the page says so.
    expect(await screen.findByText(/cancelling the GitHub runs/)).toBeInTheDocument()
    expect(stopCalls).toEqual([`POST /api/selfmod/stop/${BRANCH}`])
  })
})
