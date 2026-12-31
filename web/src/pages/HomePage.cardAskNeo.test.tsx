/* Ask Neo is part of the Home card FRAME: every built-in card gets it, and it
 * opens a fresh thread seeded with the card's name and visible text. */
import { expect, it } from 'vitest'
import { cardAskPrompt, cardLabel } from './HomePage'

it('names the card and carries what it shows', () => {
  const p = cardAskPrompt('Connected devices', 'OwnersMBP v0.6.3 -> 0.6.6\nOffline')
  expect(p).toContain('"Connected devices" card')
  expect(p).toContain('OwnersMBP v0.6.3 -> 0.6.6')
})

it('caps a huge card and marks an empty one', () => {
  expect(cardAskPrompt('X', 'a'.repeat(9000)).length).toBeLessThan(4600)
  expect(cardAskPrompt('X', '   ')).toContain('(the card is empty)')
})

it('labels built-ins from the card table', () => {
  expect(cardLabel('devices')).toBe('Connected devices')
  expect(cardLabel('activity')).toBe('Recent tasks')
})
