import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../../lib/api'
import { OtpCard } from './OtpCard'
import { DraftCard } from './DraftCard'

/* The in-thread OTP card: live code per viewer, label from the
 * viewer's own vault, a refusal (never a code) for anyone who isn't the owner. */

beforeEach(() => {
  vi.spyOn(api, 'listVault').mockResolvedValue({
    provisioned: true,
    entries: [{ id: '69', label: 'Azure sandbox MFA', kind: 'login', has_totp: true }],
  } as never)
})
afterEach(() => vi.restoreAllMocks())

const show = (meta: Record<string, unknown>) => render(
  <MemoryRouter><OtpCard meta={meta as never} /></MemoryRouter>,
)

it('shows the live code, grouped, with the entry label and a vault link', async () => {
  const otp = vi.spyOn(api, 'fetchVaultOtp').mockResolvedValue(
    { ok: true, code: '123456', period: 30, expires_in: 17 })
  show({ type: 'otp', vault_id: '69' })
  await waitFor(() => expect(screen.getByTestId('otp-card-code').textContent).toBe('123 456'))
  expect(otp).toHaveBeenCalledWith('69')
  expect(screen.getByText('Azure sandbox MFA')).toBeTruthy()
  expect(screen.getByText('17s')).toBeTruthy()
  expect(screen.getByRole('link').getAttribute('href')).toBe('/settings/vault/69')
})

it('a viewer who is not the owner gets a refusal, not a code', async () => {
  vi.spyOn(api, 'listVault').mockResolvedValue({ provisioned: true, entries: [] } as never)
  vi.spyOn(api, 'fetchVaultOtp').mockRejectedValue(new api.ApiError(404, 'Not found', {}, 'not_found'))
  show({ type: 'otp', vault_id: '69' })
  await waitFor(() => expect(screen.getByTestId('otp-card-error').textContent)
    .toMatch(/only shown to the vault entry/))
  expect(screen.queryByTestId('otp-card-code')).toBeNull()
})

it('renders nothing without a vault id', () => {
  const { container } = show({ type: 'otp' })
  expect(container.textContent).toBe('')
})

it('DraftCard dispatches type otp to the OTP card (no Send button)', async () => {
  vi.spyOn(api, 'fetchVaultOtp').mockResolvedValue(
    { ok: true, code: '654321', period: 30, expires_in: 9 })
  render(<MemoryRouter>
    <DraftCard meta={{ type: 'otp', vault_id: '69' } as never} sending={false} sent={false} onSend={() => {}} />
  </MemoryRouter>)
  await waitFor(() => expect(screen.getByTestId('otp-card-code').textContent).toBe('654 321'))
  expect(screen.queryByRole('button', { name: /send/i })).toBeNull()
})

/* FUNCTIONAL card: "Type code" goes through the same bus
 * the browser pane listens on, and reports honestly when nothing answered. */
it('Type code asks the open browser to type it and shows the ack', async () => {
  vi.spyOn(api, 'fetchVaultOtp').mockResolvedValue(
    { ok: true, code: '123456', period: 30, expires_in: 17 })
  const bus = await import('../../lib/vaultCodeBus')
  const got: string[] = []
  const off = bus.onTypeCodeRequest(async id => { got.push(id); return { ok: true, note: 'Typed into the browser.' } })
  show({ type: 'otp', vault_id: '69' })
  await waitFor(() => expect(screen.getByTestId('otp-card-code').textContent).toBe('123 456'))
  screen.getByTestId('otp-card-type').click()
  await waitFor(() => expect(screen.getByTestId('otp-card-type-result').textContent).toBe('Typed into the browser.'))
  expect(got).toEqual(['69'])
  off()
})

it('Type code with no browser open says so instead of pretending', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  try {
    vi.spyOn(api, 'fetchVaultOtp').mockResolvedValue(
      { ok: true, code: '123456', period: 30, expires_in: 17 })
    show({ type: 'otp', vault_id: '69' })
    await waitFor(() => expect(screen.getByTestId('otp-card-code').textContent).toBe('123 456'))
    screen.getByTestId('otp-card-type').click()
    await vi.advanceTimersByTimeAsync(4100)
    await waitFor(() => expect(screen.getByTestId('otp-card-type-result').textContent)
      .toMatch(/No browser window is open/))
  } finally {
    vi.useRealTimers()
  }
})
