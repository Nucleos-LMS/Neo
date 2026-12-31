import { describe, expect, it, beforeEach } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { clearPaintCache, notePaintUser, readPaint, usePaintState, writePaint } from './paintCache'

// Avery: Home, Apps and dashboard cards paint their LAST state
// since login while the fresh read is in flight. These pin the contract:
// seeded first frame, per-account scope, wiped on sign-out / dead session,
// and a failed read (null) never erasing the last good state.

beforeEach(() => {
  clearPaintCache()
  localStorage.clear()
})

describe('paintCache', () => {
  it('reads nothing before the account is known', () => {
    writePaint('k', 1)
    expect(readPaint('k')).toBeUndefined()
    expect(Object.keys(localStorage)).toHaveLength(0)
  })

  it('seeds the first render from the last state for this account', () => {
    notePaintUser('a@x.com')
    const first = renderHook(() => usePaintState<number | null>('home:n', null))
    expect(first.result.current[0]).toBeNull()
    act(() => first.result.current[1](42))
    first.unmount()
    // A fresh mount (or a reload: the value is on disk) paints 42 at once.
    const again = renderHook(() => usePaintState<number | null>('home:n', null))
    expect(again.result.current[0]).toBe(42)
    expect(again.result.current[2]).toBe(false) // not yet revalidated
    expect(JSON.parse(localStorage.getItem('neo.paint.v1.u.a@x.com.home:n')!)).toBe(42)
  })

  it('a null update (failed or reset read) does not erase the last good state', () => {
    notePaintUser('a@x.com')
    const h = renderHook(() => usePaintState<number | null>('k', null))
    act(() => h.result.current[1](7))
    act(() => h.result.current[1](null))
    h.unmount()
    expect(renderHook(() => usePaintState<number | null>('k', null)).result.current[0]).toBe(7)
  })

  it('never paints one account with another account\'s data', () => {
    notePaintUser('a@x.com')
    writePaint('k', 'first')
    notePaintUser('b@x.com')
    expect(readPaint('k')).toBeUndefined()
    writePaint('k', 'second')
    notePaintUser('a@x.com')
    expect(readPaint('k')).toBe('first')
  })

  it('signing one account out wipes only that account', () => {
    notePaintUser('a@x.com'); writePaint('k', 'first')
    notePaintUser('b@x.com'); writePaint('k', 'second')
    clearPaintCache('a@x.com')
    expect(readPaint('k')).toBe('second')
    notePaintUser('a@x.com')
    expect(readPaint('k')).toBeUndefined()
  })

  it('sign out / dead session wipes every account and the pointer', () => {
    notePaintUser('a@x.com'); writePaint('k', 'first')
    clearPaintCache()
    expect(Object.keys(localStorage).filter(k => k.startsWith('neo.paint.'))).toHaveLength(0)
    expect(readPaint('k')).toBeUndefined()
  })

  it('skips oversized entries instead of filling storage', () => {
    notePaintUser('a@x.com')
    writePaint('big', 'x'.repeat(600 * 1024))
    expect(localStorage.getItem('neo.paint.v1.u.a@x.com.big')).toBeNull()
  })
})
