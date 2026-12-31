import { describe, expect, it } from 'vitest'
import { acceptSnapshot, SNAPSHOT_MAX_CHARS, SNAPSHOT_TYPE } from './cardSnapshot'

const FRAME = 'https://anthropic-spend.apps.echo.test/t/tok/card.html'
const win = {} as Window
const other = {} as Window
const msg = (over: Partial<{ data: unknown; origin: string; source: unknown }> = {}) => ({
  data: { type: SNAPSHOT_TYPE, v: 1, html: '<!doctype html><p>$42</p>' },
  origin: 'https://anthropic-spend.apps.echo.test',
  source: win,
  ...over,
}) as unknown as MessageEvent

describe('acceptSnapshot', () => {
  it('takes the snapshot from this card frame on its own origin', () => {
    expect(acceptSnapshot(msg(), win, FRAME)).toBe('<!doctype html><p>$42</p>')
  })
  it('refuses a message from another window, even with the right origin', () => {
    expect(acceptSnapshot(msg({ source: other }), win, FRAME)).toBeNull()
  })
  it('refuses the right window speaking from another origin', () => {
    expect(acceptSnapshot(msg({ origin: 'https://evil.apps.echo.test' }), win, FRAME)).toBeNull()
  })
  it('refuses before the frame exists', () => {
    expect(acceptSnapshot(msg(), null, FRAME)).toBeNull()
  })
  it('refuses other message types and non-string or oversized html', () => {
    expect(acceptSnapshot(msg({ data: { type: 'x', html: '<p>' } }), win, FRAME)).toBeNull()
    expect(acceptSnapshot(msg({ data: { type: SNAPSHOT_TYPE, html: 5 } }), win, FRAME)).toBeNull()
    expect(acceptSnapshot(msg({ data: 'neo:card-snapshot' }), win, FRAME)).toBeNull()
    const big = 'x'.repeat(SNAPSHOT_MAX_CHARS + 1)
    expect(acceptSnapshot(msg({ data: { type: SNAPSHOT_TYPE, html: big } }), win, FRAME)).toBeNull()
  })
})
