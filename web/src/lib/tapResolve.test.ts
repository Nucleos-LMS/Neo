import { describe, expect, it } from 'vitest'
import { resolveTap } from './tapResolve'

/* Mutation checks: drop the `downAt >= swap.at` branch and the second test
 * fails (the bug comes back); drop the prev lookup and the third fails. */

const swap = { prev: [3128, 3165, 3051, 3385], at: 10_000 }

describe('resolveTap', () => {
  it('with no reorder, a tap means the row it shows', () => {
    expect(resolveTap({ taskNumber: 3051, index: 2, downAt: 10_300, swap: null })).toBe(3051)
  })

  it('a finger that went down AFTER the new order painted means the row it shows — even within a second of the swap', () => {
    // row 3 now shows 3385 (was 3051): the swap painted at 10 000, the tap began at 10 300
    expect(resolveTap({ taskNumber: 3385, index: 2, downAt: 10_300, swap })).toBe(3385)
    expect(resolveTap({ taskNumber: 3385, index: 2, downAt: 10_150, swap })).toBe(3385)
  })

  it("a touch within SEEN_MS of the paint was aimed at the drawn-over row", () => {
    expect(resolveTap({ taskNumber: 3385, index: 2, downAt: 10_000, swap })).toBe(3051)
    expect(resolveTap({ taskNumber: 3385, index: 2, downAt: 10_100, swap })).toBe(3051)
  })

  it('a finger that was already down when the order swapped means the row that was there', () => {
    expect(resolveTap({ taskNumber: 3385, index: 2, downAt: 9_900, swap })).toBe(3051)
  })

  it('an unknown pointer time or a position the old list did not have falls back to the row shown', () => {
    expect(resolveTap({ taskNumber: 3385, index: 2, swap })).toBe(3385)
    expect(resolveTap({ taskNumber: 9999, index: 40, downAt: 9_900, swap })).toBe(9999)
  })
})
