import { expect, it, vi, afterEach, beforeEach } from 'vitest'
import { render, screen, cleanup, act, fireEvent } from '@testing-library/react'

import { EditableEmailDraftCard } from './EditableEmailDraftCard'
import { getDraftStatus, updateDraft } from '../../lib/api'

// An email card whose body_html carries a table renders the table,
// and Send must not hand the server a plain body that would flatten it.

vi.mock('../../lib/api', async importOriginal => {
  const orig = await importOriginal<typeof import('../../lib/api')>()
  return {
    ...orig,
    getDraftStatus: vi.fn(async () => ({ sent: false })),
    updateDraft: vi.fn(),
    getDraftAttachments: vi.fn(async () => ({ attachments: [] })),
    getMe: vi.fn(async () => ({ email: 'owner@example.com', name: 'Avery' })),
  }
})

beforeEach(() => {
  // The server's canonical answer to a rich save: it sanitized the HTML and
  // derived the plain body from it.
  vi.mocked(updateDraft).mockReset()
  vi.mocked(updateDraft).mockImplementation(async (_t, _d, patch) => ({
    draft: {
      draft_id: 'AAMk-real', to: ['a@org7.example'], cc: [], bcc: [], subject: 'Numbers',
      body: patch.body_html ? 'derived plain' : (patch.body ?? META.body),
      body_html: patch.body_html ?? META_CLEAN,
    },
  }) as never)
  vi.mocked(getDraftStatus).mockImplementation(async () => ({ sent: false }) as never)
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })))
  vi.stubGlobal('confirm', () => true)
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const META_CLEAN = '<table><tbody><tr><th>Site</th><th>Count</th></tr><tr><td>North</td><td>3</td></tr></tbody></table>'
const META = {
  type: 'email', subject: 'Numbers', to: ['a@org7.example'],
  body: 'Site | Count\nNorth | 3',
  body_html: '<table><tr><th>Site</th><th>Count</th></tr><tr><td>North</td><td onclick="x()">3</td></tr></table><script>alert(1)</script>',
}

it('renders the sanitized table and sends without a body while rich', async () => {
  const onSend = vi.fn(async () => {})
  render(<EditableEmailDraftCard taskNumber={1} draftId="AAMk-real" meta={META as never} onSend={onSend} />)
  const rich = screen.getByTestId('email-rich-body')
  expect(rich.querySelector('table')).not.toBeNull()
  expect(rich.innerHTML).not.toMatch(/onclick|script|alert/)
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: /^send/i }))
  })
  expect(onSend).toHaveBeenCalled()
  const snap = (onSend.mock.calls[0] as unknown[])[0] as Record<string, unknown>
  expect('body' in snap).toBe(false)
  expect(String(snap.body_html)).toContain('<table>')
  expect(String(snap.body_html)).not.toMatch(/onclick|script/)
})

it('"Edit as plain text" drops back to the plain editor', async () => {
  render(<EditableEmailDraftCard taskNumber={1} draftId="AAMk-real" meta={META as never} onSend={async () => {}} />)
  fireEvent.click(screen.getByRole('button', { name: /edit as plain text/i }))
  expect(screen.queryByTestId('email-rich-body')).toBeNull()
})

// ---- In-place rich editing ----

function editCell(text: string, extra = '') {
  const rich = screen.getByTestId('email-rich-body')
  const cells = rich.querySelectorAll('td')
  cells[cells.length - 1].innerHTML = text + extra
  fireEvent.input(rich)
}

const lastPatch = () => {
  const calls = vi.mocked(updateDraft).mock.calls
  return calls[calls.length - 1]?.[2] as Record<string, unknown> | undefined
}

it('a rich edit in a table cell autosaves body_html, sanitized', async () => {
  vi.useFakeTimers()
  try {
    render(<EditableEmailDraftCard taskNumber={1} draftId="AAMk-real" meta={META as never} onSend={async () => {}} />)
    const rich = screen.getByTestId('email-rich-body')
    expect(rich.getAttribute('contenteditable')).toBe('true')
    editCell('7', '<img src="x" onerror="alert(1)">')
    expect(updateDraft).not.toHaveBeenCalled() // debounced
    await act(async () => { await vi.advanceTimersByTimeAsync(800) })
    const patch = lastPatch()!
    expect(String(patch.body_html)).toContain('<td>7</td>')
    expect(String(patch.body_html)).not.toMatch(/onerror|<img|alert/)
    expect('body' in patch).toBe(false) // the server derives the plain body
    expect(screen.getByTestId('email-rich-body')).toBeTruthy()
  } finally {
    vi.useRealTimers()
  }
})

type StatusR = Awaited<ReturnType<typeof getDraftStatus>>
const status = (body: string) => ({
  sent: false, draft: { subject: 'Numbers', to: ['a@org7.example'], cc: [], body },
}) as unknown as StatusR

it('the status poll never clobbers an in-progress (unsaved) rich edit', async () => {
  vi.useFakeTimers()
  let ext = 'Site | Count\nNorth | 3'
  vi.mocked(getDraftStatus).mockImplementation(async () => status(ext))
  try {
    render(<EditableEmailDraftCard taskNumber={1} draftId="AAMk-real" meta={META as never} onSend={async () => {}} />)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) }) // first poll: baseline
    await act(async () => { await vi.advanceTimersByTimeAsync(4_700) })
    editCell('9')
    // The next poll lands BEFORE the debounced save, reporting other text.
    ext = 'Something else entirely'
    await act(async () => { await vi.advanceTimersByTimeAsync(400) })
    expect(vi.mocked(getDraftStatus).mock.calls.length).toBeGreaterThanOrEqual(2)
    expect(updateDraft).not.toHaveBeenCalled()
    const rich = screen.getByTestId('email-rich-body')
    expect(rich.innerHTML).toContain('<td>9</td>')
    // ... and the debounced save then carries the edit.
    await act(async () => { await vi.advanceTimersByTimeAsync(400) })
    expect(String(lastPatch()!.body_html)).toContain('<td>9</td>')
  } finally {
    vi.useRealTimers()
  }
})

it('a poll that straddles a rich save does not retire the rich body', async () => {
  vi.useFakeTimers()
  const pending: ((r: StatusR) => void)[] = []
  vi.mocked(getDraftStatus).mockImplementation(() => new Promise<StatusR>(res => { pending.push(res) }))
  try {
    render(<EditableEmailDraftCard taskNumber={1} draftId="AAMk-real" meta={META as never} onSend={async () => {}} />)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    await act(async () => { pending.shift()!(status('Site | Count\nNorth | 3')) }) // baseline
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })       // poll 2 in flight
    expect(pending.length).toBe(1)
    editCell('9')
    await act(async () => { await vi.advanceTimersByTimeAsync(800) })         // rich save lands
    expect(String(lastPatch()!.body_html)).toContain('<td>9</td>')
    // Poll 2 answers with the provider draft from BEFORE the save.
    await act(async () => { pending.shift()!(status('Site | Count\nNorth | 3')) })
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
    // Poll 3: Outlook now holds our edit, flattened. Not an Outlook edit.
    await act(async () => { pending.shift()!(status('Site | Count\nAR | 9')) })
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(screen.getByTestId('email-rich-body').innerHTML).toContain('<td>9</td>')
  } finally {
    vi.useRealTimers()
  }
})

it('a real Outlook edit (text changes with no save of ours) still wins', async () => {
  vi.useFakeTimers()
  let ext = 'Site | Count\nNorth | 3'
  vi.mocked(getDraftStatus).mockImplementation(async () => status(ext))
  try {
    render(<EditableEmailDraftCard taskNumber={1} draftId="AAMk-real" meta={META as never} onSend={async () => {}} />)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    ext = 'Rewritten in Outlook'
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
    expect(screen.queryByTestId('email-rich-body')).toBeNull()
  } finally {
    vi.useRealTimers()
  }
})

it('switching to plain text retires the rich body on the server', async () => {
  render(<EditableEmailDraftCard taskNumber={1} draftId="AAMk-real" meta={META as never} onSend={async () => {}} />)
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: /edit as plain text/i }))
  })
  expect(lastPatch()).toMatchObject({ body_html: '' })
})

it('a link in the rich body opens the link popup instead of navigating', async () => {
  const meta = { ...META, body_html: '<p>Ping <a href="mailto:neo@org7.example">@Neo</a></p>' + META.body_html }
  render(<EditableEmailDraftCard taskNumber={1} draftId="AAMk-real" meta={meta as never} onSend={async () => {}} />)
  const a = screen.getByTestId('email-rich-body').querySelector('a[href="mailto:neo@org7.example"]') as HTMLElement
  expect(a).not.toBeNull()
  fireEvent.click(a)
  expect(await screen.findByText('Copy link')).toBeTruthy()
  expect(screen.getByText('Open')).toBeTruthy()
})

// ---- Both intents together: rich edit (4044) × mailto round-trip (4042) ----

const MENTION = '<p>Ping <a href="mailto:neo@org7.example">@Neo</a></p>'

it('a rich edit autosaves with the mailto @mention still a real anchor', async () => {
  vi.useFakeTimers()
  try {
    const meta = { ...META, body_html: MENTION + META.body_html }
    render(<EditableEmailDraftCard taskNumber={1} draftId="AAMk-real" meta={meta as never} onSend={async () => {}} />)
    editCell('7', '<a href="javascript:alert(1)">bad</a>')
    await act(async () => { await vi.advanceTimersByTimeAsync(800) })
    const html = String(lastPatch()!.body_html)
    expect(html).toContain('<td>7')
    expect(html).toMatch(/<a href="mailto:neo@org7\.example"[^>]*>@Neo<\/a>/)
    expect(html).not.toMatch(/javascript:/)
  } finally {
    vi.useRealTimers()
  }
})

it('Send transmits the rich body with the mailto link intact', async () => {
  const onSend = vi.fn(async () => {})
  const meta = { ...META, body_html: MENTION + META.body_html }
  render(<EditableEmailDraftCard taskNumber={1} draftId="AAMk-real" meta={meta as never} onSend={onSend} />)
  const rich = screen.getByTestId('email-rich-body')
  const a = rich.querySelector('a[href="mailto:neo@org7.example"]')
  expect(a).not.toBeNull()
  // A tap on the link inside the EDITABLE body opens the menu, not navigation.
  const ev = new MouseEvent('click', { bubbles: true, cancelable: true })
  a!.dispatchEvent(ev)
  expect(ev.defaultPrevented).toBe(true)
  expect(await screen.findByText('Copy link')).toBeTruthy()
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: /^send/i }))
  })
  const snap = (onSend.mock.calls[0] as unknown[])[0] as Record<string, unknown>
  expect('body' in snap).toBe(false)
  expect(String(snap.body_html)).toMatch(/<a href="mailto:neo@org7\.example"[^>]*>@Neo<\/a>/)
})
