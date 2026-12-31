import { expect, it } from 'vitest'
import { PIN_MAX, cleanPins, pinId, splitPinned, togglePin } from './appPins'

it('pin ids are prefixed and lowercased', () => {
  expect(pinId('conn', 'ReadAI')).toBe('conn:readai')
  expect(pinId('vault', '7')).toBe('vault:7')
})

it('toggle appends a new pin and removes an existing one', () => {
  expect(togglePin(['conn:a'], 'neo:b')).toEqual(['conn:a', 'neo:b'])
  expect(togglePin(['conn:a', 'neo:b'], 'conn:a')).toEqual(['neo:b'])
})

it('cleanPins drops malformed ids, dedupes and caps (same rule as the server)', () => {
  expect(cleanPins(['conn:a', 'slack', 'home:x', 'conn:a', ' NEO:B ', 'conn:../x'])).toEqual(['conn:a', 'neo:b'])
  expect(cleanPins('conn:a')).toEqual([])
  expect(cleanPins(Array.from({ length: 99 }, (_, i) => `conn:a${i}`))).toHaveLength(PIN_MAX)
})

it('pinned tiles come out in PIN order, and leave the rest in their own order', () => {
  const t = (pin: string) => ({ pin })
  const items = [t('builtin:skills'), t('neo:x'), t('conn:readai'), t('conn:slack')]
  const { pinned, rest } = splitPinned(items, ['conn:slack', 'builtin:skills'])
  expect(pinned.map(i => i.pin)).toEqual(['conn:slack', 'builtin:skills'])
  expect(rest.map(i => i.pin)).toEqual(['neo:x', 'conn:readai'])
})

it('a pin for an app that no longer exists simply does not render', () => {
  const { pinned, rest } = splitPinned([{ pin: 'neo:x' }], ['conn:gone', 'neo:x'])
  expect(pinned.map(i => i.pin)).toEqual(['neo:x'])
  expect(rest).toEqual([])
})
