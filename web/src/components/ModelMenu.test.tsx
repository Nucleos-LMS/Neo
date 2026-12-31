/* The older models sit under a collapsed "More models" section in
 * every picker, and a value already pinned to one still shows its own name. */
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'

const getModels = vi.fn()
vi.mock('../lib/api', async (orig) => {
  const real = await orig<typeof import('../lib/api')>()
  return { ...real, getModels: () => getModels() }
})
import { ModelSelect } from './ModelMenu'
import { TaskHeader } from './TaskHeader'

const options = [
  { id: '', label: 'Opus 5.6', sub: 'Default' },
  { id: 'claude-opus-5-6', label: 'Opus 5.6' },
  { id: 'claude-opus-5-5', label: 'Opus 5.5', legacy: true },
  { id: 'claude-haiku-4-5', label: 'Haiku 4.5', legacy: true },
  { id: 'gpt-x', label: 'GPT X', provider: 'openai' },
]
const more = () => screen.getByRole('button', { name: 'More models' })
const row = (name: string) => screen.queryByRole('menuitemradio', { name })

afterEach(() => getModels.mockReset())

it('folds the older models under a closed "More models" and opens it on a tap', () => {
  const onChange = vi.fn()
  render(<ModelSelect ariaLabel="Model for X" options={options} value="claude-opus-5-6" onChange={onChange} />)
  fireEvent.click(screen.getByRole('button', { name: 'Model for X: Opus 5.6' }))
  expect(more().getAttribute('aria-expanded')).toBe('false')
  expect(row('Opus 5.5')).toBeNull()
  expect(row('GPT XExperimental')).not.toBeNull()   // external models stay on top
  fireEvent.click(more())
  fireEvent.click(row('Opus 5.5')!)
  expect(onChange).toHaveBeenCalledWith('claude-opus-5-5')
  expect(screen.queryByRole('menu')).toBeNull()
})

it('a legacy value shows its label, and its section opens with it', () => {
  render(<ModelSelect ariaLabel="M" options={options} value="claude-haiku-4-5" onChange={() => {}} />)
  fireEvent.click(screen.getByRole('button', { name: 'M: Haiku 4.5' }))
  expect(row('Haiku 4.5')!.getAttribute('aria-checked')).toBe('true')
})

it('scrolling inside the menu keeps it open, Escape closes it', () => {
  render(<ModelSelect ariaLabel="M" options={options} value="" onChange={() => {}} />)
  fireEvent.click(screen.getByRole('button', { name: /^M:/ }))
  fireEvent.scroll(screen.getByRole('menu'))
  expect(screen.queryByRole('menu')).not.toBeNull()
  fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
  expect(screen.queryByRole('menu')).toBeNull()
})

const header = (model: string) => render(
  <MemoryRouter><TaskHeader taskNumber={7} title="t" model={model} onChangeModel={() => {}} /></MemoryRouter>)

it('the thread picker folds older models and names a legacy pin', async () => {
  getModels.mockResolvedValue({ models: options, labels: {} })
  header('claude-opus-5-5')
  await waitFor(() => screen.getByRole('button', { name: /^Model: Opus 5\.5/ }))
})

it('a pin the org no longer offers still shows its own name', async () => {
  getModels.mockResolvedValue({ models: options.slice(0, 2), labels: { 'claude-opus-4-8': 'Opus 4.8' } })
  header('claude-opus-4-8')
  await waitFor(() => screen.getByRole('button', { name: /^Model: Opus 4\.8 / }))
})

// The default row and the model it runs right now are one choice, not two.
const dflt = (resolves_to?: string, label = 'Opus 5.6') => [{ ...options[0], label, resolves_to }, ...options.slice(1)]
const openHeader = async (models: typeof options, model: string, name: string) => {
  getModels.mockResolvedValue({ models, labels: {} })
  header(model)
  fireEvent.click(await screen.findByRole('button', { name: `Model: ${name} (tap to change)` }))
}
const names = () => screen.getAllByRole('menuitemradio').map(r => r.textContent)
const checked = () => screen.getAllByRole('menuitemradio').filter(r => r.getAttribute('aria-checked') === 'true')
  .map(r => r.textContent)

it('shows the default model once, as the default row', async () => {
  await openHeader(dflt('claude-opus-5-6'), '', 'Opus 5.6')
  expect(names()).toEqual(['Opus 5.6Default', 'GPT XExperimental'])
  expect(checked()).toEqual(['Opus 5.6Default'])
})

it("a thread pinned to the default's id shows the default row selected", async () => {
  await openHeader(dflt('claude-opus-5-6'), 'claude-opus-5-6', 'Opus 5.6')
  expect(names()).toEqual(['Opus 5.6Default', 'GPT XExperimental'])
  expect(checked()).toEqual(['Opus 5.6Default'])
})

it.each([undefined, 'claude-unlisted'])('keeps every row when the default resolves to %s', async (id) => {
  await openHeader(dflt(id, 'Something'), 'claude-opus-5-6', 'Opus 5.6')
  expect(names()).toEqual(['SomethingDefault', 'Opus 5.6', 'GPT XExperimental'])
  expect(checked()).toEqual(['Opus 5.6'])
})

it('keeps the explicit row when the allowlist drops the default row', async () => {
  await openHeader(options.slice(1), 'claude-opus-5-6', 'Opus 5.6')
  expect(names()).toEqual(['Opus 5.6', 'GPT XExperimental'])
  expect(checked()).toEqual(['Opus 5.6'])
})

it('a default on an older model is not repeated under More models', async () => {
  await openHeader(dflt('claude-opus-5-5', 'Opus 5.5'), 'claude-opus-5-5', 'Opus 5.5')
  expect(more().getAttribute('aria-expanded')).toBe('false')   // the selected row is on top
  fireEvent.click(more())
  expect(names()).toEqual(['Opus 5.5Default', 'Opus 5.6', 'GPT XExperimental', 'Haiku 4.5'])
  expect(checked()).toEqual(['Opus 5.5Default'])
})
