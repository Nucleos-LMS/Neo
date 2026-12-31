import { expect, it } from 'vitest'
import { withRefreshNonce } from './cardRefresh'

it('leaves the first load alone and adds a nonce after', () => {
  const u = 'https://ops-board.apps.echo.org7.example/t/TOK/card'
  expect(withRefreshNonce(u, 0)).toBe(u)
  expect(withRefreshNonce(u, 1)).toBe(u + '?r=1')
  expect(withRefreshNonce(u + '?compact=1', 2)).toBe(u + '?compact=1&r=2')
})

it('replaces a previous nonce instead of stacking them, and keeps the hash', () => {
  const u = 'https://x.example/t/TOK/card?compact=1&r=3#top'
  expect(withRefreshNonce(u, 4)).toBe('https://x.example/t/TOK/card?compact=1&r=4#top')
  expect(withRefreshNonce('https://x.example/t/TOK/card?r=1', 2)).toBe('https://x.example/t/TOK/card?r=2')
})
