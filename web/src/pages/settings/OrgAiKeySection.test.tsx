import { beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'

vi.mock('../../lib/api', () => ({ getOrgAiKey: vi.fn(), setOrgAiKey: vi.fn() }))
import * as api from '../../lib/api'
import { OrgAiKeySection } from './OrgAiKeySection'

const KEY = 'sk-ant-api03-invented-example'
beforeEach(() => vi.clearAllMocks())

it('saves a key, clears the field and never shows it back', async () => {
  vi.mocked(api.getOrgAiKey).mockResolvedValue({ configured: false, source: '' })
  vi.mocked(api.setOrgAiKey).mockResolvedValue({ configured: true, source: 'card' })
  const { container } = render(<OrgAiKeySection superAdmin />)
  const input = await screen.findByLabelText('Organization AI API key') as HTMLInputElement
  expect(input.type).toBe('password')
  fireEvent.change(input, { target: { value: ` ${KEY} ` } })
  fireEvent.click(screen.getByRole('button', { name: 'Save key' }))
  await screen.findByText(/Key saved/)
  expect(api.setOrgAiKey).toHaveBeenCalledWith(KEY)
  expect(input.value).toBe('')
  expect(container.innerHTML).not.toContain(KEY)
  expect(screen.getByRole('button', { name: 'Replace key' })).toBeTruthy()
})

it('a refusal is shown and nothing claims to be saved', async () => {
  vi.mocked(api.getOrgAiKey).mockResolvedValue({ configured: false, source: '' })
  vi.mocked(api.setOrgAiKey).mockRejectedValue(new Error('not a key'))
  render(<OrgAiKeySection superAdmin />)
  fireEvent.change(await screen.findByLabelText('Organization AI API key'), { target: { value: 'x' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save key' }))
  await screen.findByText('not a key')
  expect(screen.queryByText(/Key saved/)).toBeNull()
})

it('a key set on the server is reported, with no field that could not work', async () => {
  vi.mocked(api.getOrgAiKey).mockResolvedValue({ configured: true, source: 'server' })
  render(<OrgAiKeySection superAdmin />)
  await screen.findByText(/environment file/)
  expect(screen.queryByLabelText('Organization AI API key')).toBeNull()
})

it('is absent, and asks the server nothing, for anyone but a super admin', () => {
  const { container } = render(<OrgAiKeySection superAdmin={false} />)
  expect(container.innerHTML).toBe('')
  expect(api.getOrgAiKey).not.toHaveBeenCalled()
})
