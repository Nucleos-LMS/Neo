import { expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

vi.mock('../../lib/api', async orig => ({
  ...(await orig<typeof import('../../lib/api')>()),
  getParticipants: vi.fn(),
}))
import * as api from '../../lib/api'
import { ParticipantsRow } from './ParticipantsRow'

const mount = () => render(<MemoryRouter><ParticipantsRow taskNumber={1} /></MemoryRouter>)

it('the owner chip uses the name on file, not the address', async () => {
  vi.mocked(api.getParticipants).mockResolvedValue({
    owner: 'it-admin@example.com', owner_name: 'Robin Vale', participants: [],
  })
  mount()
  expect(await screen.findByText('Robin Vale')).toBeTruthy()
  expect(screen.queryByText('It Admin')).toBeNull()
})

it('falls back to the address when there is no name', async () => {
  vi.mocked(api.getParticipants).mockResolvedValue({
    owner: 'avery.lane@example.com', owner_name: '', participants: [],
  })
  mount()
  expect(await screen.findByText('Avery Lane')).toBeTruthy()
})
