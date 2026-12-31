import { describe, expect, it } from 'vitest'
import { createPaintTracker, eventTime } from './paintedOrder'
import { resolveTap } from './tapResolve'

/* Mutation checks: make commit() stamp `at` immediately (the old rule) and
 * "queued behind the redraw" fails; make prev the last COMMIT instead of the
 * last PAINT and "two commits before a frame" fails. */

const A = 3625, B = 3128, C = 3051

describe('paint tracker: taps open what was on screen', () => {
  it("owner's case: ABC on screen, BAC committed but not drawn, tap row 1 opens A", () => {
    const tr = createPaintTracker()
    tr.commit([A, B, C]); tr.paint([A, B, C], 1000)
    tr.commit([B, A, C]) // nav-back refetch lands, frame not drawn yet
    // the row under the finger is now B's node; the finger landed at 1500
    expect(resolveTap({ taskNumber: B, index: 0, downAt: 1500, swap: tr.swap() })).toBe(A)
  })

  it('a touch queued behind the redraw still means the old row', () => {
    const tr = createPaintTracker()
    tr.commit([A, B, C]); tr.paint([A, B, C], 1000)
    tr.commit([B, A, C])
    tr.paint([B, A, C], 2200) // main thread was busy; BAC first drawn at 2200
    // finger landed at 1500 (event timeStamp) even though the handler ran after 2200
    expect(resolveTap({ taskNumber: B, index: 0, downAt: 1500, swap: tr.swap() })).toBe(A)
  })

  it('once BAC has been on screen long enough to read, row 1 opens B', () => {
    const tr = createPaintTracker()
    tr.commit([A, B, C]); tr.paint([A, B, C], 1000)
    tr.commit([B, A, C]); tr.paint([B, A, C], 2200)
    expect(resolveTap({ taskNumber: B, index: 0, downAt: 2600, swap: tr.swap() })).toBe(B)
  })

  it('two commits before a frame: the old row is the one that was DRAWN', () => {
    const tr = createPaintTracker()
    tr.commit([A, B, C]); tr.paint([A, B, C], 1000)
    tr.commit([B, A, C])
    tr.commit([C, B, A]) // never drawn
    expect(resolveTap({ taskNumber: C, index: 0, downAt: 1500, swap: tr.swap() })).toBe(A)
  })

  it('an unchanged re-render is not a swap', () => {
    const tr = createPaintTracker()
    tr.commit([A, B, C]); tr.paint([A, B, C], 1000)
    expect(tr.commit([A, B, C])).toBe(false)
    expect(resolveTap({ taskNumber: A, index: 0, downAt: 1001, swap: tr.swap() })).toBe(A)
  })

  it('eventTime normalises epoch timestamps onto the performance clock', () => {
    expect(eventTime(1500, 2000, 1_700_000_000_000)).toBe(1500)
    expect(eventTime(1_699_999_999_500, 2000, 1_700_000_000_000)).toBe(1500)
  })
})
