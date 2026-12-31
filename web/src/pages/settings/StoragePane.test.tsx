import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'

vi.mock('../../lib/api', async orig => ({
  ...await orig<typeof import('../../lib/api')>(),
  getMe: vi.fn(async () => ({ email: 'avery@example.com', role: 'super_admin' })),
  getStorage: vi.fn(), setStorage: vi.fn(), runStorage: vi.fn(),
}))
import * as api from '../../lib/api'
import { StoragePane } from './StoragePane'

const GB = 1024 ** 3
const row = (key: string, value: string | number | boolean, more = {}): api.StorageRow => ({
  key, kind: typeof value === 'boolean' ? 'switch' : typeof value === 'number' ? 'number' : 'amount',
  label: `Label ${key}`, help: `Help ${key}`, unit: typeof value === 'number' ? '%' : '',
  min: 0, max: 100, value, text: String(value), source: 'default',
  source_name: `NEO_STORAGE_${key.toUpperCase()}`, meaning: `means ${key}`,
  reset_to: 'the default', shipped: String(value), ...more,
})
const view = (more: Partial<api.StorageView> = {}): api.StorageView => ({
  state: 'saved', reason: '',
  rows: [row('budget', '7%', { source: 'saved' }), row('start_pct', 61, { source: 'config' }),
    row('clean_jobs', true)],
  explain: ['The rule in words.'], kept: 'Your documents.',
  disk: { total: 100 * GB, used: 40 * GB, free: 60 * GB },
  temp: { bytes: 3 * GB, at: 1, budget: 7 * GB, start: 4 * GB, target: 2 * GB, by_kind: { 'job folders': 3 * GB } },
  threads: [{ name: 'A thread', bytes: GB }], running: false, preview: null, last: null, ...more,
})
const run = (at: number): api.StorageRun => ({
  at, freed_bytes: 2 * GB, by_kind: { packages: { count: 4, bytes: 2 * GB } },
  items: [{ kind: 'packages', path: '/w/thread-1/node_modules', bytes: 2 * GB }],
  last_removal: { at, freed_bytes: 2 * GB, by_kind: { packages: { count: 4, bytes: 2 * GB } } },
})

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(api.getStorage).mockResolvedValue(view())
})
const input = (key: string) => screen.findByLabelText(`Label ${key}`) as Promise<HTMLInputElement>

it('shows every setting with its value, where it comes from and what it means', async () => {
  render(<StoragePane />)
  expect((await input('budget')).value).toBe('7%')
  expect(screen.getByTestId('source-budget').textContent).toBe('Saved here')
  expect(screen.getByTestId('source-start_pct').textContent).toBe('Server config (NEO_STORAGE_START_PCT)')
  expect(screen.getByTestId('source-clean_jobs').textContent).toBe('Default')
  expect(screen.getByTestId('meaning-budget').textContent).toBe('means budget')
  expect(screen.getByText('The rule in words.')).toBeTruthy()
  expect(screen.getByText('Your documents.')).toBeTruthy()
})

it('saves only what changed', async () => {
  vi.mocked(api.setStorage).mockResolvedValue(view({ rows: [row('budget', '9%', { source: 'saved' })] }))
  render(<StoragePane />)
  fireEvent.change(await input('budget'), { target: { value: '9%' } })
  fireEvent.click(screen.getByLabelText('Label clean_jobs'))
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))
  await screen.findByText(/^Saved\./)
  expect(api.setStorage).toHaveBeenCalledWith({ budget: '9%', clean_jobs: false })
})

it('resets one setting and keeps what is typed in another', async () => {
  vi.mocked(api.setStorage).mockResolvedValue(view({
    rows: [row('budget', '5%'), row('start_pct', 61), row('clean_jobs', true)] }))
  render(<StoragePane />)
  fireEvent.change(await input('start_pct'), { target: { value: '55' } })
  fireEvent.click(within(screen.getByTestId('row-budget')).getByRole('button', { name: /Reset to default/ }))
  await waitFor(() => expect(screen.getByTestId('source-budget').textContent).toBe('Default'))
  expect(api.setStorage).toHaveBeenCalledWith({ budget: null })
  expect((await input('budget')).value).toBe('5%')
  expect((await input('start_pct')).value).toBe('55')
  expect(within(screen.getByTestId('row-budget')).queryByRole('button')).toBeNull()
})

it('shows the reason when a value is refused, and keeps what was typed', async () => {
  vi.mocked(api.setStorage).mockRejectedValue(new api.ApiError(400, 'must be below'))
  render(<StoragePane />)
  fireEvent.change(await input('start_pct'), { target: { value: '1' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))
  expect((await screen.findAllByText('must be below')).length).toBeGreaterThan(0)
  expect((await input('start_pct')).value).toBe('1')
})

it('previews, then cleans, and shows both results', async () => {
  vi.mocked(api.runStorage).mockResolvedValue({ started: true })
  render(<StoragePane />)
  const look = await screen.findByRole('button', { name: 'Preview' })
  vi.mocked(api.getStorage).mockResolvedValue(view({ preview: run(5) }))
  fireEvent.click(look)
  expect((await screen.findByTestId('storage-preview', {}, { timeout: 4000 })).textContent).toContain('2 GB')
  expect(screen.getByText('/w/thread-1/node_modules')).toBeTruthy()
  vi.mocked(api.getStorage).mockResolvedValue(view({ last: run(6) }))
  fireEvent.click(screen.getByRole('button', { name: 'Clean now' }))
  await waitFor(() => expect(screen.getByTestId('storage-last').textContent).toContain('2 GB'), { timeout: 4000 })
  expect(vi.mocked(api.runStorage).mock.calls).toEqual([['preview'], ['clean']])
}, 12_000)

it('a cleaning something else started ends on the page too', async () => {
  vi.mocked(api.getStorage).mockResolvedValue(view({ running: true }))
  render(<StoragePane />)
  const clean = await screen.findByRole('button', { name: 'Clean now' }) as HTMLButtonElement
  expect(clean.disabled).toBe(true)
  vi.mocked(api.getStorage).mockResolvedValue(view({ last: run(6) }))
  await waitFor(() => expect(clean.disabled).toBe(false), { timeout: 4000 })
}, 12_000)

it('a damaged setting is explained and cleaning is off', async () => {
  vi.mocked(api.getStorage).mockResolvedValue(view({ state: 'unreadable', reason: 'It is damaged.' }))
  render(<StoragePane />)
  expect((await screen.findByRole('alert')).textContent).toContain('It is damaged.')
  expect((screen.getByRole('button', { name: 'Clean now' }) as HTMLButtonElement).disabled).toBe(true)
})

it('an admin who may not change it is told so', async () => {
  vi.mocked(api.getStorage).mockRejectedValue(new api.ApiError(403, 'no'))
  render(<StoragePane />)
  await screen.findByText('Only a super admin can see and change storage settings.')
})

it('the page holds no copy of a setting', () => {
  const src = readFileSync(resolve(__dirname, 'StoragePane.tsx'), 'utf8')
  expect(src).not.toMatch(/budget'|start_pct|target_pct|idle_days|keep_free|warn_pct|job_delay/)
  expect(src).not.toMatch(/\d\s?%|\d+ (GB|days|minutes)\b/)
})
