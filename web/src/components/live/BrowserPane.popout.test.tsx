import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'

// The SAME pane, popped out into its own window:
// one-tap sign-in incl. the authenticator code, Dock to side, the notice
// banner and the vault card fill. A fake socket plays the server.

// Pane Pilot: with a task, picking an entry runs the WHOLE sign-in
// server-side (POST /browser-pane/{task}/pilot); no secret reaches this
// browser. The real ApiError keeps the pane's 404/405 fallback check honest.
vi.mock('../../lib/api', async (importOriginal) => ({
  ApiError: (await importOriginal<typeof import('../../lib/api')>()).ApiError,
  runPanePilot: vi.fn(async () => ({ ok: true })),
  listVault: vi.fn(async () => ({
    provisioned: true,
    entries: [
      { id: 'ms', label: 'Work M365', kind: 'login', url: 'https://admin.microsoft.com',
        username: 'avery@org7.example', has_password: true, has_totp: false },
      { id: 'codes', label: 'MS authenticator', kind: 'login', url: 'https://login.microsoftonline.com',
        username: 'Sample M365 admin', has_totp: true },
      { id: 'gh', label: 'GitHub', kind: 'login', url: 'https://github.com', username: 'owner', has_password: true },
      { id: 'amex', label: 'Test Card', kind: 'card', brand: 'amex', last4: '0005' },
      { id: 'visa', label: '', kind: 'card', brand: 'Visa', last4: '4242' },
    ],
  })),
  revealVaultEntry: vi.fn(async () => ({ entry: { username: 'avery@org7.example', password: 'pw-from-reveal' } })),
  fetchVaultOtp: vi.fn(async (id: string) => ({ code: id === 'codes' ? '654321' : '000000', period: 30, expires_in: 20 })),
}))

vi.mock('../../lib/openExternal', () => ({ openExternal: vi.fn() }))
import { openExternal } from '../../lib/openExternal'
import { BrowserPane, cardEntries, cardFillText } from './BrowserPane'
import { ApiError, fetchVaultOtp, revealVaultEntry, runPanePilot } from '../../lib/api'

class FakeWS {
  static last: FakeWS | null = null
  static OPEN = 1
  readyState = 1
  url: string
  sent: Record<string, unknown>[] = []
  onopen: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  constructor(url: string) {
    this.url = url
    FakeWS.last = this
  }
  send(s: string) {
    this.sent.push(JSON.parse(s))
  }
  close() {}
  emit(m: Record<string, unknown>) {
    act(() => this.onmessage?.({ data: JSON.stringify(m) }))
  }
}

beforeEach(() => {
  localStorage.clear()
  vi.mocked(runPanePilot).mockReset().mockResolvedValue({ ok: true } as never)
  vi.mocked(revealVaultEntry).mockClear()
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true, devices: [] }))))
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const MS = 'https://login.microsoftonline.com/common/oauth2'

function popped(extra: Partial<Parameters<typeof BrowserPane>[0]> = {}) {
  render(<BrowserPane task={7} url="" platform="microsoft" runtime="OwnersMBP" cs="cs-9" takeover standalone onClose={() => {}} {...extra} />)
  const ws = FakeWS.last!
  act(() => ws.onopen?.())
  ws.emit({ t: 'ready', where: 'device', device: 'OwnersMBP', url: MS, control: 'you' })
  return ws
}

it('popped out it reattaches to the SAME session: takeover=1, the wizard session, the device', () => {
  const ws = popped()
  const u = new URL(ws.url, 'http://x')
  expect(u.pathname).toBe('/ws/browser-session/microsoft')
  expect(u.searchParams.get('takeover')).toBe('1')
  expect(u.searchParams.get('cs')).toBe('cs-9')
  expect(u.searchParams.get('runtime')).toBe('OwnersMBP')
  expect(u.searchParams.get('task')).toBe('7')
})

it('popped out, the key button (PaneVault) signs in AND fills the authenticator code', async () => {
  const ws = popped()
  fireEvent.click(screen.getAllByRole('button', { name: 'Sign in from vault' })[0])
  const row = (await screen.findByText('Work M365')).closest('li')!
  fireEvent.click(within(row).getByRole('button', { name: 'Sign in' }))
  await waitFor(() => expect(runPanePilot).toHaveBeenCalledWith(7, { vault_entry_id: 'ms', platform: 'microsoft' }))
  // Server-side: the password is never revealed to this browser or put on the socket.
  expect(revealVaultEntry).not.toHaveBeenCalled()
  expect(ws.sent.some(m => m.t === 'vault_signin')).toBe(false)
  ws.emit({ t: 'otp_wanted' })
  await waitFor(() => expect(ws.sent.find(m => m.t === 'vault_otp')).toEqual({ t: 'vault_otp', code: '654321' }))
  expect(fetchVaultOtp).toHaveBeenCalledWith('codes')
})

it('popped out, the one-tap bar runs the whole sign-in too', async () => {
  const ws = popped()
  ws.emit({ t: 'login', user: true, pass: true, otp: false, chooser: false })
  fireEvent.click(await screen.findByText('Sign in as avery@org7.example'))
  await waitFor(() => expect(runPanePilot).toHaveBeenCalledWith(7, { vault_entry_id: 'ms', platform: 'microsoft' }))
  expect(revealVaultEntry).not.toHaveBeenCalled()
  ws.emit({ t: 'otp_wanted' })
  await waitFor(() => expect(ws.sent.find(m => m.t === 'vault_otp')).toEqual({ t: 'vault_otp', code: '654321' }))
})

it('an older server with no pilot (404) falls back to the socket sign-in', async () => {
  vi.mocked(runPanePilot).mockRejectedValueOnce(new ApiError(404, 'Not found'))
  const ws = popped()
  ws.emit({ t: 'login', user: true, pass: true, otp: false, chooser: false })
  fireEvent.click(await screen.findByText('Sign in as avery@org7.example'))
  await waitFor(() => expect(ws.sent.some(m => m.t === 'vault_signin')).toBe(true))
  expect(ws.sent.find(m => m.t === 'vault_signin')).toMatchObject({ username: 'avery@org7.example', password: 'pw-from-reveal' })
})

it('a pilot that stopped (422) does NOT fall back: no reveal, nothing on the socket', async () => {
  vi.mocked(runPanePilot).mockRejectedValueOnce(new ApiError(422, 'need_human'))
  const ws = popped()
  ws.emit({ t: 'login', user: true, pass: true, otp: false, chooser: false })
  fireEvent.click(await screen.findByText('Sign in as avery@org7.example'))
  await waitFor(() => expect(runPanePilot).toHaveBeenCalledTimes(1))
  await act(async () => { await Promise.resolve() })
  expect(revealVaultEntry).not.toHaveBeenCalled()
  expect(ws.sent.some(m => m.t === 'vault_signin')).toBe(false)
})

it('Dock to side hands the live page back; there is no Pop out in the window', () => {
  const dock = vi.fn()
  const ws = popped({ onDock: dock, onPopOut: vi.fn() })
  ws.emit({ t: 'nav', url: 'https://login.microsoftonline.com/next' })
  expect(screen.queryByRole('button', { name: 'Pop out' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Dock to side' }))
  expect(dock).toHaveBeenCalledTimes(1)
  expect(String(dock.mock.calls[0][0])).toMatch(/^https:\/\/login\.microsoftonline\.com\//)
})

it('docked there is Pop out and no Dock to side', () => {
  render(<BrowserPane task={7} url={MS} onClose={() => {}} onPopOut={vi.fn()} onDock={vi.fn()} />)
  expect(screen.getByRole('button', { name: 'Pop out' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Dock to side' })).toBeNull()
  expect(new URL(FakeWS.last!.url, 'http://x').searchParams.get('takeover')).toBeNull()
})

it('a server notice (device fell back) shows plainly and can be dismissed', () => {
  const ws = popped()
  ws.emit({ t: 'notice', msg: "Avery's Mac mini is offline, using Avery's MacBook Air." })
  expect(screen.getByTestId('pane-notice').textContent).toContain("Mac mini is offline, using Avery's MacBook Air.")
  fireEvent.click(within(screen.getByTestId('pane-notice')).getByRole('button', { name: 'Dismiss' }))
  expect(screen.queryByTestId('pane-notice')).toBeNull()
})

describe.each([
  ['docked', false],
  ['popped out', true],
])('card fill, %s', (_name, standalone) => {
  function pane() {
    render(<BrowserPane task={7} url="https://shop.example/checkout" runtime="OwnersMBP" standalone={standalone} onClose={() => {}} />)
    const ws = FakeWS.last!
    act(() => ws.onopen?.())
    ws.emit({ t: 'ready', where: 'device', device: 'OwnersMBP', url: 'https://shop.example/checkout', control: 'you' })
    return ws
  }

  it('no offer until the page has card fields', () => {
    pane()
    expect(screen.queryByTestId('card-offer')).toBeNull()
  })

  it('lists ONLY cards (label + last4), and a tap asks the server to fill', async () => {
    const ws = pane()
    ws.emit({ t: 'payment', has: true, fields: ['number', 'exp', 'cvc'], unreachable: [] })
    expect(screen.getByTestId('card-offer').textContent).toContain('This page asks for a card.')
    fireEvent.click(screen.getByRole('button', { name: 'Fill card' }))
    const list = await screen.findByRole('list', { name: 'Cards in your vault' })
    await within(list).findByRole('button', { name: 'Visa ending 4242' }) // the vault list loads async
    const items = within(list).getAllByRole('button').map(b => b.textContent)
    expect(items).toEqual(['Test Card ending 0005', 'Visa ending 4242'])
    fireEvent.click(within(list).getByRole('button', { name: 'Visa ending 4242' }))
    expect(ws.sent).toContainEqual({ t: 'vault_card_fill', entry_id: 'visa' })
    expect(ws.sent.some(m => 'number' in m || 'card_number' in m)).toBe(false) // only the id goes out
    expect(screen.getByTestId('card-note').textContent).toBe('Filling the card…')
    ws.emit({ t: 'card_fill_result', ok: true, filled: { number: true, exp: true, cvc: false }, unreachable: [] })
    expect(screen.getByTestId('card-note').textContent).toBe(
      'Card filled. Check it, then place the order yourself. Fill the security code on the page.')
  })

  it('a card box in a cross-origin frame is named plainly, with no Fill button', () => {
    const ws = pane()
    ws.emit({ t: 'payment', has: true, fields: [], unreachable: ['js.stripe.com'] })
    const offer = screen.getByTestId('card-offer')
    expect(offer.textContent).toContain("The card box here is from js.stripe.com, in a separate secure frame Neo can't reach. Type the card there yourself.")
    expect(within(offer).queryByRole('button', { name: 'Fill card' })).toBeNull()
  })

  it('the offer goes away when the page no longer asks', () => {
    const ws = pane()
    ws.emit({ t: 'payment', has: true, fields: ['number'], unreachable: [] })
    ws.emit({ t: 'payment', has: false, fields: [], unreachable: [] })
    expect(screen.queryByTestId('card-offer')).toBeNull()
  })
})

describe('card fill wording', () => {
  it('names an unreachable frame on failure and on a partial fill', () => {
    expect(cardFillText({ ok: false, unreachable: ['js.stripe.com'] })).toBe(
      "Couldn't fill the card. The card box from js.stripe.com is in a separate secure frame Neo can't reach. Type the card there yourself.")
    expect(cardFillText({ ok: true, filled: { number: false, exp: true, cvc: true }, unreachable: ['pay.adyen.com'] })).toBe(
      "Card filled. Check it, then place the order yourself. Fill the card number on the page. The card box from pay.adyen.com is in a separate secure frame Neo can't reach. Type the card there yourself.")
  })
  it('says what went wrong otherwise', () => {
    expect(cardFillText({ ok: false, error: 'not_a_card' })).toBe('That vault entry is not a card.')
    expect(cardFillText({ ok: false, error: 'no_field' })).toBe("Couldn't find the card fields on this page.")
    expect(cardFillText({ ok: true, filled: { number: true, exp: true, cvc: true } })).toBe(
      'Card filled. Check it, then place the order yourself.')
  })
  it('only kind=card entries are offered', () => {
    expect(cardEntries([{ id: 'a', kind: 'login' }, { id: 'b', kind: 'card' }, { id: 'c', kind: 'note' }] as never).map(e => e.id)).toEqual(['b'])
    expect(cardEntries(null)).toEqual([])
  })
})

// Avery: out of Neo entirely, in the device's own browser.
it.each([false, true])('"Open in your browser" hands the CURRENT page to the OS browser (standalone=%s)', standalone => {
  vi.mocked(openExternal).mockClear()
  const ws = popped({ standalone })
  ws.emit({ t: 'nav', url: 'https://portal.example.com/home' })
  fireEvent.click(screen.getByRole('button', { name: 'Open in your browser' }))
  expect(openExternal).toHaveBeenCalledWith('https://portal.example.com/home')
})

it('no "Open in your browser" before the pane has a web page', () => {
  render(<BrowserPane task={7} url="" onClose={() => {}} />)
  expect(screen.queryByRole('button', { name: 'Open in your browser' })).toBeNull()
})
