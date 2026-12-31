import { afterEach, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { DraftCard } from './DraftCard'

afterEach(() => vi.restoreAllMocks())

const CART = { type: 'cart', merchant: 'Acme Store', checkout_url: 'https://shop.example.com/cart' }

it.each([
  ['Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)', 'Open on my Mac'],
  ['Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'Open on my computer'],
  ['Mozilla/5.0 (Linux; Android 14; Pixel 8) Mobile', 'Open on my computer'],
])('a cart opens on "my Mac" only when read on a Mac (%s)', (ua, label) => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue(ua)
  render(<DraftCard meta={CART as never} sending={false} sent={false} onSend={() => {}} />)
  expect(screen.getByRole('button', { name: label })).toBeTruthy()
})
