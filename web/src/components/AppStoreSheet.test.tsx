import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { AppStoreSheet } from './AppStoreSheet'
import { actionLabel, errorText, filterApps, type StoreApp } from '../lib/appStore'

// App Store sheet. Fictional apps only.

const base = (o: Partial<StoreApp>): StoreApp => ({
  slug: 'x', name: 'X', category: '', icon: '', description: '', publisher: 'pat@example.test',
  provenance: null, latest: { version: '1.0.0', notes: '' }, access: [], installed: null, update: null, ...o,
})
const FRESH = base({
  slug: 'acme_media', name: 'Acme Media', description: 'Clips and captions',
  access: ['Contact media.example.test.'],
})
const UPD = base({ access: ['Old line already granted.'],
  slug: 'bolt_notes', name: 'Bolt Notes', installed: '1.0.0', latest: { version: '1.1.0', notes: 'Exports' },
  update: { release: { version: '1.1.0', notes: 'Exports' },
    diff: { added: ['Use files you hand it in a task.'], removed: [], needs_grant: true } },
})
const CURRENT = base({ slug: 'calm_timer', name: 'Calm Timer', installed: '2.0.0' })

let calls: { url: string; body: any }[] = []
let failNext: string | null = null

beforeEach(() => {
  calls = []
  failNext = null
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const body = init?.body ? JSON.parse(String(init.body)) : null
    calls.push({ url, body })
    if (url === '/api/app-store') return new Response(JSON.stringify({ apps: [FRESH, UPD, CURRENT] }))
    if (failNext) {
      const e = failNext
      failNext = null
      return new Response(JSON.stringify({ error: e }), { status: 403 })
    }
    return new Response(JSON.stringify({ ok: true }))
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

it('pure helpers', () => {
  expect(actionLabel(FRESH)).toBe('Get')
  expect(actionLabel(UPD)).toBe('Update')
  expect(actionLabel(CURRENT)).toBe('Installed')
  expect(filterApps([FRESH, UPD], 'captions').map(a => a.slug)).toEqual(['acme_media'])
  expect(filterApps([FRESH, UPD], '  ')).toHaveLength(2)
  expect(errorText('regrant_required')).toMatch(/more access/)
})

it('browse -> detail shows the plain access lines -> Allow sends literal true', async () => {
  render(<AppStoreSheet onClose={() => {}} />)
  fireEvent.click(await screen.findByText('Acme Media'))
  expect(screen.getByText('If you install it, this app can:')).toBeTruthy()
  expect(screen.getByText('Contact media.example.test.')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Allow and install' }))
  await screen.findByText('Acme Media is installed.')
  const inst = calls.find(c => c.url.endsWith('/acme_media/install'))!
  expect(inst.body).toEqual({ accept_permissions: true })
})

it('update shows only the NEW access and asks to Allow', async () => {
  render(<AppStoreSheet onClose={() => {}} />)
  fireEvent.click(await screen.findByText('Bolt Notes'))
  expect(screen.getByText('This update asks for more access')).toBeTruthy()
  expect(screen.getByText('Use files you hand it in a task.')).toBeTruthy()
  expect(screen.getByText(/current version keeps working/)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Allow and update' }))
  await waitFor(() => expect(calls.some(c => c.url.endsWith('/bolt_notes/update'))).toBe(true))
})

it('an up-to-date app offers no button', async () => {
  render(<AppStoreSheet onClose={() => {}} />)
  fireEvent.click(await screen.findByText('Calm Timer'))
  expect(screen.getByText('You have version 2.0.0, the newest one.')).toBeTruthy()
  expect(screen.queryByRole('button', { name: /install|update/i })).toBeNull()
})

it('a refusal reads as plain English', async () => {
  render(<AppStoreSheet onClose={() => {}} />)
  fireEvent.click(await screen.findByText('Acme Media'))
  failNext = 'permissions_not_accepted'
  fireEvent.click(screen.getByRole('button', { name: 'Allow and install' }))
  expect((await screen.findByRole('alert')).textContent).toMatch(/tap Allow/)
})

it('update never re-lists access already granted', async () => {
  render(<AppStoreSheet onClose={() => {}} />)
  fireEvent.click(await screen.findByText('Bolt Notes'))
  expect(screen.queryByText('Old line already granted.')).toBeNull()
})

it('a pinned person can unpin, and only a pinned one', async () => {
  render(<AppStoreSheet onClose={() => {}} />)
  fireEvent.click(await screen.findByText('Acme Media'))
  expect(screen.queryByRole('button', { name: /unpin/i })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Back' }))
  fireEvent.click(await screen.findByText('Calm Timer'))
  fireEvent.click(screen.getByRole('button', { name: 'Unpin from version 2.0.0' }))
  expect((await screen.findByRole('status')).textContent).toMatch(/as it is today/)
  expect(calls.some(c => c.url === '/api/app-store/calm_timer/unpin')).toBe(true)
  expect(screen.queryByRole('button', { name: /unpin/i })).toBeNull()
})

it('a version that cannot run says why and does not claim to be fine', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
    apps: [{ ...CURRENT, problem: 'Nothing was run. Update, or unpin the app.' }] }))))
  render(<AppStoreSheet onClose={() => {}} />)
  fireEvent.click(await screen.findByText('Calm Timer'))
  expect(screen.getByRole('alert').textContent).toMatch(/Nothing was run/)
  expect(screen.queryByText(/the newest one/)).toBeNull()
  expect(screen.getByRole('button', { name: /unpin/i })).toBeTruthy()
})
