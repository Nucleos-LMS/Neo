import { describe, expect, it } from 'vitest'
import {
  acceptHeight, applyHeight, clampCardHeight, HEIGHT_TYPE, initialFit,
  MAX_CARD_PX, MIN_CARD_PX,
} from './cardHeight'

const FRAME = 'https://anthropic-spend.apps.echo.test/t/tok/card.html'
const win = {} as Window
const other = {} as Window
const msg = (over: Partial<{ data: unknown; origin: string; source: unknown }> = {}) => ({
  data: { type: HEIGHT_TYPE, v: 2, h: 410, vh: 352 },
  origin: 'https://anthropic-spend.apps.echo.test',
  source: win,
  ...over,
}) as unknown as MessageEvent

describe('acceptHeight', () => {
  it('takes the height from this card frame on its own origin', () => {
    expect(acceptHeight(msg(), win, FRAME)).toEqual({ h: 410, vh: 352 })
  })
  it('refuses a message from another window, even with the right origin', () => {
    expect(acceptHeight(msg({ source: other }), win, FRAME)).toBeNull()
  })
  it('refuses the right window speaking from another origin', () => {
    expect(acceptHeight(msg({ origin: 'https://evil.apps.echo.test' }), win, FRAME)).toBeNull()
    expect(acceptHeight(msg({ origin: 'null' }), win, FRAME)).toBeNull()
  })
  it('refuses before the frame exists, or with an unparseable frame url', () => {
    expect(acceptHeight(msg(), null, FRAME)).toBeNull()
    expect(acceptHeight(msg(), win, 'not a url')).toBeNull()
  })
  it('refuses other types and anything but a finite positive number', () => {
    expect(acceptHeight(msg({ data: { type: 'neo:card-snapshot', h: 400 } }), win, FRAME)).toBeNull()
    for (const h of ['400', NaN, Infinity, -5, 0, null, { valueOf: () => 400 }]) {
      expect(acceptHeight(msg({ data: { type: HEIGHT_TYPE, h } }), win, FRAME)).toBeNull()
    }
    expect(acceptHeight(msg({ data: 'neo:card-height' }), win, FRAME)).toBeNull()
  })
  it('treats a missing or bad viewport height as unknown (0)', () => {
    expect(acceptHeight(msg({ data: { type: HEIGHT_TYPE, h: 300, vh: 'x' } }), win, FRAME))
      .toEqual({ h: 300, vh: 0 })
  })
})

describe('applyHeight', () => {
  it('clamps to a sane range', () => {
    expect(clampCardHeight(10)).toBe(MIN_CARD_PX)
    expect(clampCardHeight(99999)).toBe(MAX_CARD_PX)
    expect(clampCardHeight(400.4)).toBe(400)
  })
  it('grows a card whose content overflows, and shrinks one with room to spare', () => {
    let f = applyHeight(initialFit(), { h: 410, vh: 352 })
    expect(f.h).toBe(410)
    f = applyHeight(f, { h: 410, vh: 410 })          // fits now: stays
    expect(f.h).toBe(410)
    f = applyHeight(f, { h: 260, vh: 410 })          // data got shorter
    expect(f.h).toBe(260)
  })
  it('a page that fills exactly 100vh keeps the height it has', () => {
    const f = applyHeight(initialFit(), { h: 352, vh: 352 })
    expect(f).toMatchObject({ h: 352, frozen: false })
    expect(applyHeight(f, { h: 352, vh: 352 }).h).toBe(352)
  })
  it('a viewport-tied page (100vh + a margin) does not ratchet: it freezes at the default', () => {
    let f = applyHeight(initialFit(), { h: 372, vh: 352 })   // over by 20
    expect(f.h).toBe(372)
    f = applyHeight(f, { h: 392, vh: 372 })                  // over by 20 again
    expect(f).toMatchObject({ h: null, frozen: true })
    expect(applyHeight(f, { h: 600, vh: 352 })).toBe(f)      // and stays put
  })
  it('content still loading may grow twice by different amounts', () => {
    let f = applyHeight(initialFit(), { h: 400, vh: 352 })
    f = applyHeight(f, { h: 640, vh: 400 })
    expect(f).toMatchObject({ h: 640, frozen: false })
  })
})
