import { expect, it, vi, afterEach, beforeEach } from 'vitest'
import { render, cleanup, act } from '@testing-library/react'

import { EditableEmailDraftCard } from './EditableEmailDraftCard'
import { getDraftStatus } from '../../lib/api'

// A card sent before sent cards kept their rich body shows its tables and
// numbered lists flattened into run-together text. The status poll is off for
// sent cards, so the card must ask ONCE for the sent message's rich body.

vi.mock('../../lib/api', async importOriginal => {
  const orig = await importOriginal<typeof import('../../lib/api')>()
  return {
    ...orig,
    getDraftStatus: vi.fn(),
    getDraftAttachments: vi.fn(async () => ({ attachments: [] })),
    getMe: vi.fn(async () => ({ email: 'owner@example.com', name: 'Owner' })),
  }
})

const statusMock = vi.mocked(getDraftStatus)
const TABLE = '<p>Status</p><table><tbody><tr><td>1</td><td>Product1</td></tr></tbody></table>'

beforeEach(() => {
  statusMock.mockReset()
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function mount(meta: Record<string, unknown>) {
  return render(
    <EditableEmailDraftCard
      taskNumber={1}
      draftId="AAMk-sent-card"
      meta={{ type: 'email', subject: 'Status', to: ['member@example.com'], sent: true, ...meta } as never}
      onSend={async () => {}}
    />,
  )
}

it('a sent card with a flat body fetches the sent rich body once and renders the table', async () => {
  statusMock.mockResolvedValue({
    sent: true, scheduled_at: null,
    draft: { subject: 'Status', to: ['member@example.com'], cc: [], body: 'Status\n\n1 | Product1', body_html: TABLE },
  })
  const { container } = mount({ body: 'Status 1Product1' })
  await act(async () => { await new Promise(r => setTimeout(r, 20)) })
  expect(statusMock).toHaveBeenCalledTimes(1)
  expect(container.querySelector('table')).not.toBeNull()
})

it('a sent card that already has its rich body does not fetch', async () => {
  const { container } = mount({ body: 'Status', body_html: TABLE })
  await act(async () => { await new Promise(r => setTimeout(r, 20)) })
  expect(statusMock).not.toHaveBeenCalled()
  expect(container.querySelector('table')).not.toBeNull()
})
