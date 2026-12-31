import { afterEach, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../../lib/api'
import { EditableBufferDraftCard } from './EditableBufferDraftCard'

afterEach(() => vi.restoreAllMocks())

const show = (scheduled_at: number | null) => {
  const status = vi.spyOn(api, 'getDraftStatus').mockResolvedValue({ sent: false, scheduled_at } as never)
  render(<MemoryRouter>
    <EditableBufferDraftCard taskNumber={1} draftId="b1" onSend={async () => {}}
      meta={{ type: 'buffer', body: 'Hello there', channels: ['linkedin'] } as never} />
  </MemoryRouter>)
  return status
}
const publish = () => screen.getByRole('button', { name: /publish/i }) as HTMLButtonElement

it('a planned post cannot also be published by hand', async () => {
  show(32472241440)
  await waitFor(() => expect(publish().disabled).toBe(true))
})

it('a post without a plan can be published', async () => {
  const status = show(null)
  await waitFor(() => expect(status).toHaveBeenCalled())
  expect(publish().disabled).toBe(false)
})
