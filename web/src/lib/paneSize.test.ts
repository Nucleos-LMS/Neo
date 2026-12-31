import { beforeEach, describe, expect, it } from 'vitest'
import { PANE_MIN_W, PANE_WIDTH_KEY, clampPaneWidth, readPaneWidth, widthFromPointer, writePaneWidth } from './paneSize'

describe('paneSize', () => {
  beforeEach(() => localStorage.clear())

  it('docked: never squeezes the thread below its minimum', () => {
    expect(clampPaneWidth(5000, 1440, false)).toBe(1440 - 280)
    expect(clampPaneWidth(100, 1440, false)).toBe(PANE_MIN_W)
    expect(clampPaneWidth(800, 1440, false)).toBe(800)
  })

  it('overlay: may take the whole window, never more', () => {
    expect(clampPaneWidth(5000, 820, true)).toBe(820)
    expect(clampPaneWidth(600, 820, true)).toBe(600)
  })

  it('a tiny window never yields a min above the window', () => {
    expect(clampPaneWidth(10, 300, true)).toBe(300)
  })

  it('dragging the left edge left makes the dock wider', () => {
    expect(widthFromPointer(1440 - 900, 1440, false)).toBe(900)
    expect(widthFromPointer(200, 820, true)).toBe(620)
  })

  it('remembers the width and ignores junk', () => {
    expect(readPaneWidth()).toBeNull()
    writePaneWidth(760.4)
    expect(readPaneWidth()).toBe(760)
    localStorage.setItem(PANE_WIDTH_KEY, 'abc')
    expect(readPaneWidth()).toBeNull()
    writePaneWidth(null)
    expect(localStorage.getItem(PANE_WIDTH_KEY)).toBeNull()
  })
})
