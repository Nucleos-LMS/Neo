/* Settings > Releases cut flow: the page offers the live commit to cut (no
 * hand-typed sha needed), lists the latest builds, and shows a commit for
 * live, beta and stable alike. */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const api = vi.hoisted(() => ({
  getNeoReleases: vi.fn(),
  getMe: vi.fn(),
  cutNeoBeta: vi.fn(),
  publishNeoStable: vi.fn(),
}))
vi.mock('../../lib/api', async (orig) => ({
  ...(await orig<typeof import('../../lib/api')>()),
  getNeoReleases: api.getNeoReleases,
  getMe: api.getMe,
  cutNeoBeta: api.cutNeoBeta,
  publishNeoStable: api.publishNeoStable,
  getNeoSigningKey: vi.fn(() => new Promise(() => {})),
}))

import { NeoReleasesPane } from './NeoUpdatesPane'
import { initiator, publishBlockedReason, sameSha } from './ReleaseCutFlow'

const LIVE = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
const BETA = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
const OLD = 'cccccccccccccccccccccccccccccccccccccccc'

function payload(over: Record<string, unknown> = {}) {
  return {
    gates: { publisher_enabled: true, signing_key_present: true, signing_key_label: 'k', ready: true },
    channels: {
      beta: { version: '2026.11.20.2', published_at: '2026-11-20T22:02:10Z', source_sha: BETA },
      stable: { version: '2026.11.17.2', published_at: '2026-11-17T17:13:49Z', source_sha: OLD },
    },
    history: { beta: [], stable: [] }, artifacts: [], bootstrap: { present: false },
    jobs: [
      { id: 'cut-beta-20261120T220005Z-79044', action: 'cut-beta', state: 'done', sha: BETA,
        by: 'owner@example.org', via: 'neo task 12', result: { version: '2026.11.20.2' },
        finished_at: '2026-11-20T22:02:10Z', current: true },
      { id: 'cut-beta-20261120T072215Z-1064', action: 'cut-beta', state: 'failed',
        sha: 'dddddddddddddddddddddddddddddddddddddddd', by: 'owner@example.org',
        error_summary: 'Build check: 2 problems in 1 file', finished_at: '2026-11-20T07:23:52Z',
        current: false, superseded: true,
        superseded_by: { job: 'cut-beta-20261120T220005Z-79044', version: '2026.11.20.2' } },
    ],
    live: {
      sha: LIVE, subject: 'Merge selfmod/update-progress (ffffffffffff) into the batch candidate',
      committed_at: '2026-11-20T23:16:35Z', branch: 'unify/identity-vault-p0',
      in_channels: [], in_artifacts: [],
    },
    since_beta: {
      base: BETA, count: 2, truncated: false, items: [
        { sha: LIVE, title: 'neo updates: record install steps', branch: 'selfmod/update-progress',
          at: '2026-11-20T23:16:35Z', merge: true, commits: 4, approver: 'owner@example.org' },
        { sha: 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee', title: 'Desktop app: one-click download',
          branch: null, at: '2026-11-20T22:25:09Z', merge: false, commits: 1, approver: null },
      ],
    },
    beta_up_to_date: false,
    commit_url_base: 'https://github.com/Acme/Neo/commit/',
    ...over,
  }
}

async function renderPane(p: Record<string, unknown>) {
  api.getMe.mockResolvedValue({ role: 'super_admin', email: 'a@example.org' })
  api.getNeoReleases.mockResolvedValue(p)
  render(<MemoryRouter><NeoReleasesPane /></MemoryRouter>)
  return await screen.findByTestId('ready-to-release')
}

beforeEach(() => {
  api.cutNeoBeta.mockReset().mockResolvedValue({ job: 'cut-beta-x', state: 'queued' })
  api.publishNeoStable.mockReset().mockResolvedValue({ job: 'publish-x', state: 'queued' })
})

describe('Ready to release', () => {
  it('shows the live commit, what changed since beta, and one cut button for live', async () => {
    const card = await renderPane(payload())
    expect(within(card).getByText(/Merge selfmod\/update-progress/)).toBeTruthy()
    expect(within(card).getAllByText('aaaaaaa').length).toBeGreaterThan(0)
    expect(within(card).getByText(/not in any release yet/)).toBeTruthy()
    expect(within(card).getByText('2 changes since beta 2026.11.20.2')).toBeTruthy()
    const list = within(card).getByTestId('changes-since-beta')
    expect(within(list).getByText('neo updates: record install steps')).toBeTruthy()
    expect(list.textContent).toContain('approved by owner@example.org')
    expect(list.textContent).toContain('4 commits')
    const link = within(list).getByText('eeeeeee') as HTMLAnchorElement
    expect(link.href).toBe('https://github.com/Acme/Neo/commit/eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee')
    expect(link.title).toBe('eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee')
    const cut = within(card).getByText('Cut beta from live (aaaaaaa)', { selector: 'button' }) as HTMLButtonElement
    await waitFor(() => expect(cut.disabled).toBe(false))
    fireEvent.click(cut)
    await waitFor(() => expect(api.cutNeoBeta).toHaveBeenCalledWith(LIVE))
  })

  it('says beta is up to date and offers no cut when live is the beta', async () => {
    const card = await renderPane(payload({
      beta_up_to_date: true,
      live: { ...payload().live, sha: BETA, in_channels: ['beta'] },
      since_beta: { base: BETA, count: 0, items: [], truncated: false },
    }))
    expect(within(card).getByTestId('beta-up-to-date').textContent).toBe('Beta is up to date with live.')
    expect(within(card).queryByText(/Cut beta from live/)).toBeNull()
    expect(within(card).getByText(/on beta/)).toBeTruthy()
  })

  it('keeps the typed-sha box, collapsed under Advanced', async () => {
    const card = await renderPane(payload())
    const details = card.querySelector('details') as HTMLDetailsElement
    expect(details.open).toBe(false)
    expect(within(details).getByText('Advanced: build a specific commit')).toBeTruthy()
    expect(within(details).getByPlaceholderText('commit sha')).toBeTruthy()
  })

  it('survives an older server with no live block', async () => {
    const p = payload()
    delete (p as Record<string, unknown>).live
    delete (p as Record<string, unknown>).since_beta
    const card = await renderPane(p)
    expect(within(card).getByText(/Could not read the live commit/)).toBeTruthy()
    expect(within(card).queryByText(/Cut beta from live/)).toBeNull()
  })

  it('cut from live is disabled while a job runs', async () => {
    const p = payload()
    p.jobs = [{ id: 'cut-beta-20261120T235000Z-1', action: 'cut-beta', state: 'running', sha: LIVE,
      created_at: '2026-11-20T23:50:00Z', current: true } as never, ...p.jobs]
    const card = await renderPane(p)
    const cut = within(card).getByText('Cut beta from live (aaaaaaa)', { selector: 'button' }) as HTMLButtonElement
    expect(cut.disabled).toBe(true)
  })
})

describe('Channels', () => {
  it('shows a commit for live, beta AND stable', async () => {
    await renderPane(payload())
    const row = (k: string) => document.querySelector(`tr[data-channel="${k}"]`) as HTMLElement
    expect(row('live').textContent).toContain('aaaaaaa')
    expect(row('beta').textContent).toContain('bbbbbbb')
    expect(row('stable').textContent).toContain('ccccccc')
    expect(row('stable').textContent).toContain('2026.11.17.2')
    expect(within(row('beta')).getByText('Publish to stable', { selector: 'button' })).toBeTruthy()
  })

  it('explains the missing Publish button when beta is already stable', async () => {
    const p = payload()
    p.channels.stable = { ...p.channels.beta }
    await renderPane(p)
    expect(screen.queryByText('Publish to stable', { selector: 'button' })).toBeNull()
    expect(screen.getByTestId('publish-hidden-reason').textContent)
      .toBe('Beta is already on stable. Cut a new beta to publish.')
  })
})

describe('Recent builds', () => {
  it('lists builds with version, commit, result, time and who started them', async () => {
    await renderPane(payload())
    const list = screen.getByTestId('recent-builds')
    const rows = list.querySelectorAll('li')
    expect(rows).toHaveLength(2)
    expect(rows[0].textContent).toContain('2026.11.20.2')
    expect(rows[0].textContent).toContain('bbbbbbb')
    expect(rows[0].textContent).toContain('Done')
    expect(rows[0].textContent).toContain('neo task 12 for owner@example.org')
    // The old build-check failure is resolved, not red.
    expect(rows[1].textContent).toContain('Failed · Resolved')
    expect(rows[1].querySelector('.text-red-700')).toBeNull()
  })

  it('offers Publish this to stable only on the current beta when it is newer than stable', async () => {
    await renderPane(payload())
    const rows = screen.getByTestId('recent-builds').querySelectorAll('li')
    const btn = within(rows[0] as HTMLElement).getByText('Publish this to stable', { selector: 'button' }) as HTMLButtonElement
    expect(within(rows[1] as HTMLElement).queryByText('Publish this to stable')).toBeNull()
    await waitFor(() => expect(btn.disabled).toBe(false))
    fireEvent.click(btn)
    await waitFor(() => expect(api.publishNeoStable).toHaveBeenCalledWith('2026.11.20.2'))
  })

  it('no publish button on an older successful build that is no longer the beta', async () => {
    const p = payload()
    p.jobs = [...p.jobs, { id: 'cut-beta-20261119T100000Z-1', action: 'cut-beta', state: 'done',
      sha: 'c'.repeat(40), by: 'owner@example.org', result: { version: '2026.11.19.1' },
      finished_at: '2026-11-19T10:05:00Z', current: false } as never]
    await renderPane(p)
    const rows = screen.getByTestId('recent-builds').querySelectorAll('li')
    expect(rows).toHaveLength(3)
    expect(rows[2].textContent).toContain('2026.11.19.1')
    expect(within(rows[2] as HTMLElement).queryByText('Publish this to stable')).toBeNull()
  })

  it('no publish button once that build is already on stable', async () => {
    const p = payload()
    p.channels.stable = { ...p.channels.beta }
    await renderPane(p)
    expect(screen.queryByText('Publish this to stable')).toBeNull()
    expect(screen.getByTestId('recent-builds').textContent).toContain('on beta and stable')
  })
})

describe('helpers', () => {
  it('initiator says how a job was started', () => {
    expect(initiator({ by: 'mailbox953@mail.example' })).toBe('mailbox953@mail.example')
    expect(initiator({ by: 'mailbox953@mail.example', via: 'browser' })).toBe('mailbox953@mail.example (browser)')
    expect(initiator({ by: 'mailbox953@mail.example', via: 'neo task 7' })).toBe('neo task 7 for mailbox953@mail.example')
    expect(initiator({ by: '', via: 'neo task 7' })).toBe('neo task 7')
    expect(initiator({ by: null, via: 'browser' })).toBe('browser')
  })

  it('publishBlockedReason', () => {
    const ch = (b: string | null, s: string | null) => ({ channels: {
      beta: b ? { version: b } : null, stable: s ? { version: s } : null } } as never)
    expect(publishBlockedReason(ch('1', '1'))).toBe('Beta is already on stable. Cut a new beta to publish.')
    expect(publishBlockedReason(ch('2', '1'))).toBeNull()
    expect(publishBlockedReason(ch(null, '1'))).toBe('Nothing on beta yet. Cut a beta first.')
  })

  it('sameSha matches a prefix of at least 7', () => {
    expect(sameSha(LIVE, LIVE.slice(0, 12))).toBe(true)
    expect(sameSha(LIVE, LIVE.slice(0, 6))).toBe(false)
    expect(sameSha(LIVE, BETA)).toBe(false)
    expect(sameSha(null, LIVE)).toBe(false)
  })
})
