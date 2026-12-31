import { beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'

vi.mock('../../lib/api', () => ({ getSafeDefaults: vi.fn(), setSafeDefault: vi.fn() }))
import * as api from '../../lib/api'
import { SafeDefaultsSection } from './SafeDefaultsSection'

const START = { caller_id_required: true, update_record_days: '90' }
beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(api.getSafeDefaults).mockResolvedValue(START)
})

it('shows what is in force and saves each choice on its own', async () => {
  vi.mocked(api.setSafeDefault).mockImplementation(async p => ({ ...START, ...p }))
  render(<SafeDefaultsSection superAdmin />)
  const check = await screen.findByRole('checkbox') as HTMLInputElement
  expect(check.checked).toBe(true)
  fireEvent.click(check)
  await screen.findByText('Saved.')
  expect(api.setSafeDefault).toHaveBeenCalledWith({ caller_id_required: false })
  fireEvent.change(screen.getByLabelText(/expire after/), { target: { value: '30' } })
  expect(api.setSafeDefault).toHaveBeenCalledWith({ update_record_days: '30' })
})

it('is absent, and asks the server nothing, for anyone but a super admin', () => {
  const { container } = render(<SafeDefaultsSection superAdmin={false} />)
  expect(container.innerHTML).toBe('')
  expect(api.getSafeDefaults).not.toHaveBeenCalled()
})
