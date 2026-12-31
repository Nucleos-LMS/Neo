import { describe, expect, it } from 'vitest'
import { placePanel, type PlaceInput } from './visibleArea'

/* iPhone 390x844, keyboard 336 tall, iOS panned the visual viewport 120 down:
 * the visible area is y 120..628. */
const base: PlaceInput = {
  placement: 'auto',
  below: 500,
  anchorTop: 480,
  area: { top: 0, bottom: 844, keyboard: false },
  panelH: 0,
  gutter: 12,
  minRoomBelow: 240,
  fieldInside: false,
}
const kb = { top: 120, bottom: 628, keyboard: true }

describe('placePanel', () => {
  it('keyboard down: flips above a trigger near the foot, capped to the room above', () => {
    const p = placePanel({ ...base, below: 800, anchorTop: 780, panelH: 400 })
    expect(p.flipUp).toBe(true)
    expect(p.top + 400).toBe(772) // panel bottom sits 8px above the trigger
    expect(p.maxHeight).toBe(780 - 8 - 12)
  })

  it('keyboard down: a header menu that fits below its trigger stays where it was (only capped to the screen)', () => {
    const p = placePanel({ ...base, placement: 'below', below: 60, anchorTop: 40, panelH: 300 })
    expect(p.top).toBe(60)
    expect(p.flipUp).toBe(false)
  })

  it('keyboard up, field inside: the panel is inside the visible area even though its trigger moved above it', () => {
    // the trigger scrolled out the TOP of the visible area
    const p = placePanel({ ...base, area: kb, below: 60, anchorTop: 40, panelH: 400, fieldInside: true })
    expect(p.top).toBeGreaterThanOrEqual(kb.top + 12)
    expect(p.top + 400).toBeLessThanOrEqual(kb.bottom - 12)
  })

  it('keyboard up, field inside: a panel taller than the area is capped to it, search box (the top) kept on screen', () => {
    const p = placePanel({ ...base, area: kb, below: 500, anchorTop: 480, panelH: 900, fieldInside: true })
    expect(p.maxHeight).toBe(628 - 120 - 24)
    expect(p.top).toBe(120 + 12)
  })

  it('the old failure: pinned above a trigger that moved up, the top used to leave the screen', () => {
    // trigger now at y 300 (visible area top 120): old code anchored the panel
    // bottom at 292 with maxHeight = innerHeight room, putting its top < 0.
    const p = placePanel({ ...base, area: kb, below: 320, anchorTop: 300, panelH: 420, fieldInside: true })
    expect(p.top).toBeGreaterThanOrEqual(kb.top)
    expect(p.top + Math.min(420, p.maxHeight!)).toBeLessThanOrEqual(kb.bottom)
  })

  it('keyboard up but the field is elsewhere: a below-menu is capped to the room above the keyboard', () => {
    const p = placePanel({ ...base, placement: 'below', area: kb, below: 400, anchorTop: 380, panelH: 500 })
    expect(p.top + Math.min(500, p.maxHeight!)).toBeLessThanOrEqual(kb.bottom - 12)
  })
})

describe('placePanel on a short screen', () => {
  it('lets a below-placed panel that cannot fit use the whole visible area', () => {
    const r = placePanel({
      area: { top: 0, bottom: 390, height: 390, width: 844, keyboard: false },
      placement: 'below', anchorTop: 100, below: 140, panelH: 440, gutter: 8, minRoomBelow: 0, fieldInside: false,
    } as never)
    expect(r.maxHeight).toBe(374)
    expect(r.top).toBe(8)
  })
})
