import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'

import type { PaneBadge } from '../../lib/api'

// A background Pane Pilot can stop on a password page, and the thread needs a
// way into that live browser from any device. The
// header Browser button attaches to the server's session (takeover) when one
// exists. It is ALWAYS there: with no session it is an idle globe that opens
// a fresh pane.

let badge: PaneBadge = { session: false }
const getPaneBadge = vi.fn(async () => badge)
vi.mock('../../lib/api', async orig => ({
  ...(await orig<typeof import('../../lib/api')>()),
  getPaneBadge: (...a: unknown[]) => getPaneBadge(...(a as [])),
}))
const pinBrowserPane = vi.fn(async () => undefined)
vi.mock('../../hooks/usePins', () => ({
  pinBrowserPane: (...a: unknown[]) => pinBrowserPane(...(a as [])),
}))

import { BrowserHeaderButton, PilotNeedsYouAction } from './BrowserHeaderButton'
import { FRESH_PANE_URL, closeBrowserPane, getBrowserPane, parsePilotNeedsHuman } from '../../lib/browserPane'

beforeEach(() => {
  closeBrowserPane()
  getPaneBadge.mockClear()
})
afterEach(() => {
  closeBrowserPane()
})

async function mount(task = 3695) {
  const r = render(<BrowserHeaderButton taskNumber={task} />)
  await act(async () => {
    await Promise.resolve()
    await Promise.resolve()
  })
  return r
}

it('is ALWAYS shown: with no session it is a muted idle globe ("Where is the button?")', async () => {
  badge = { session: false }
  const { container } = await mount()
  expect(getPaneBadge).toHaveBeenCalledWith(3695, expect.anything())
  const btn = screen.getByRole('button', { name: 'Open browser' })
  expect(btn.getAttribute('title')).toBe('Open browser')
  expect(btn.getAttribute('data-state')).toBe('idle')
  expect(btn.className).toContain('text-ink-muted')
  expect(container.querySelector('[data-browser-dot]')).toBeNull()
})

it('is shown before the first badge answer arrives (no flash of nothing)', () => {
  getPaneBadge.mockImplementationOnce(() => new Promise<PaneBadge>(() => {}))
  render(<BrowserHeaderButton taskNumber={3695} />)
  expect(screen.getByRole('button', { name: 'Open browser' })).toBeTruthy()
})

it('the idle globe opens a FRESH pane the way a clicked link does (no takeover)', async () => {
  badge = { session: false }
  await mount()
  pinBrowserPane.mockClear()
  fireEvent.click(screen.getByRole('button', { name: 'Open browser' }))
  const pane = getBrowserPane()
  expect(pane).toMatchObject({ task: 3695, url: FRESH_PANE_URL })
  expect(pane?.takeover).toBeUndefined()
  expect(pane?.platform).toBeUndefined()
  // The engine refuses a web session without an http(s) start URL.
  expect(FRESH_PANE_URL).toMatch(/^https:\/\//)
  // Same as a link: the page is auto-pinned so Back/reload can return to it.
  expect(pinBrowserPane).toHaveBeenCalledWith(3695, FRESH_PANE_URL, {})
})

it('after the idle tap the button reads as this window\'s open browser', async () => {
  badge = { session: false }
  await mount()
  fireEvent.click(screen.getByRole('button', { name: 'Open browser' }))
  expect(await screen.findByRole('button', { name: 'Browser' })).toBeTruthy()
})

it('shows "needs you" for a stopped pilot and a tap opens THAT session with takeover', async () => {
  badge = {
    session: true,
    state: 'needs_you',
    url: 'https://accounts.google.com/v3/signin/challenge/pwd',
    platform: 'web',
    runtime: 'desktop',
    device: 'Owners-MacBook-Air.local',
  }
  await mount()
  const btn = screen.getByRole('button', { name: 'Browser: needs you' })
  expect(btn.textContent).toContain('Needs you')
  expect(btn.getAttribute('title')).toContain('Owners-MacBook-Air.local')
  fireEvent.click(btn)
  expect(getBrowserPane()).toMatchObject({
    task: 3695,
    url: 'https://accounts.google.com/v3/signin/challenge/pwd',
    takeover: true,
  })
})

it('shows a Neo-driving dot while a pilot runs', async () => {
  badge = { session: true, state: 'neo', url: 'https://example.com/' }
  const { container } = await mount()
  expect(screen.getByRole('button', { name: 'Browser: Neo is driving' })).toBeTruthy()
  expect(container.querySelector('[data-browser-dot="neo"]')).not.toBeNull()
})

it('stays visible when this window already has the pane open, even with no server session', async () => {
  badge = { session: false }
  await act(async () => {
    const { openBrowserPane } = await import('../../lib/browserPane')
    openBrowserPane(3695, 'https://example.com/')
  })
  await mount()
  expect(screen.getByRole('button', { name: 'Browser' })).toBeTruthy()
})

it("another thread's open pane does not make this thread's button attach to it", async () => {
  badge = { session: false }
  await act(async () => {
    const { openBrowserPane } = await import('../../lib/browserPane')
    openBrowserPane(1, 'https://example.com/')
  })
  await mount(3695)
  fireEvent.click(screen.getByRole('button', { name: 'Open browser' }))
  expect(getBrowserPane()).toMatchObject({ task: 3695, url: FRESH_PANE_URL })
})

const WAKE =
  '🧭 **Pane Pilot stopped** (background run 2d232bd9): "Sign in to Google Cloud". ' +
  'Summary: Reached the password page. Needs the human: Google is asking for the account password ' +
  'Page: https://accounts.google.com/v3/signin/challenge/pwd ' +
  'Look at the pane now (pane_status + read) and carry the task on; ask the user only for what the page itself needs from them.'

it('parses a pilot stop that needs the human, and nothing else', () => {
  expect(parsePilotNeedsHuman(WAKE)).toEqual({
    ask: 'Google is asking for the account password',
    url: 'https://accounts.google.com/v3/signin/challenge/pwd',
  })
  expect(parsePilotNeedsHuman(`⏰ **Reminder:** ${WAKE}`)?.ask).toBe('Google is asking for the account password')
  expect(parsePilotNeedsHuman('🧭 **Pane Pilot finished** (background run x): "Sign in". Summary: done.')).toBeNull()
  expect(parsePilotNeedsHuman('Needs the human: just someone quoting it')).toBeNull()
  expect(parsePilotNeedsHuman('')).toBeNull()
})

it("the pilot stop's Open browser opens the thread's session with takeover", () => {
  render(<PilotNeedsYouAction taskNumber={3695} ask="Google password" url="https://accounts.google.com/x" />)
  fireEvent.click(screen.getByRole('button', { name: 'Open browser' }))
  expect(getBrowserPane()).toMatchObject({ task: 3695, url: 'https://accounts.google.com/x', takeover: true })
})

// ONE BROWSER: the card and the header open the
// TAB the worker drives, not a URL Auto may open somewhere else.
it('a pilot stop names its tab, and the card opens exactly that tab', () => {
  const body = `${WAKE.replace(' Look at', ' Tab: E9295CA2FF00 Look at')}`
  expect(parsePilotNeedsHuman(body)).toEqual({
    ask: 'Google is asking for the account password',
    url: 'https://accounts.google.com/v3/signin/challenge/pwd',
    tab: 'E9295CA2FF00',
  })
  render(<PilotNeedsYouAction taskNumber={3695} ask="pw" url="https://accounts.google.com/x" tab="E9295CA2FF00" />)
  fireEvent.click(screen.getByRole('button', { name: 'Open browser' }))
  expect(getBrowserPane()).toMatchObject({ task: 3695, tab: 'E9295CA2FF00', takeover: true })
})

it("the header opens the badge's tab (the one Neo is driving)", async () => {
  badge = { session: true, state: 'neo', url: 'https://console.example.com/', runtime: 'server', tab: 'WORKER1' }
  await mount()
  fireEvent.click(screen.getByRole('button', { name: 'Browser: Neo is driving' }))
  expect(getBrowserPane()).toMatchObject({ task: 3695, tab: 'WORKER1', takeover: true })
})

it('a pane already open here on ANOTHER tab is retargeted, not just re-shown', async () => {
  const { openBrowserPane, openThreadBrowser } = await import('../../lib/browserPane')
  openBrowserPane(3695, 'https://example.com/mine', { tab: 'MINE' })
  const before = getBrowserPane()!.nonce
  await new Promise(r => setTimeout(r, 2))
  openThreadBrowser(3695, { url: 'https://console.example.com/', tab: 'WORKER1' })
  expect(getBrowserPane()).toMatchObject({ tab: 'WORKER1', takeover: true })
  expect(getBrowserPane()!.nonce).not.toBe(before)
  // same tab: just the dock, the live pane is kept
  const kept = getBrowserPane()!.nonce
  openThreadBrowser(3695, { url: 'https://console.example.com/', tab: 'WORKER1' })
  expect(getBrowserPane()!.nonce).toBe(kept)
})
