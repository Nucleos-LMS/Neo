import { describe, it, expect } from 'vitest'
import { bottomInsetPx } from './appViewport'

/**
 * The home-indicator padding decision (lib/appViewport BAND MISFIRE).
 * The old rule — `screen.height - innerHeight >= 30` means a
 * bottom system band, so drop the inset — misfired on every install with the
 * OPAQUE status bar (index.html,): there the shortfall is the
 * status bar itself. No case below depends on a particular device: the same
 * rule must hold for any screen size.
 */
describe('bottomInsetPx', () => {
  it('opaque status bar: the shortfall is the status bar, keep env() (the 874/812 readout)', () => {
    expect(bottomInsetPx({ screenH: 874, fullInner: 812, sat: 0, sab: 34 })).toBeNull()
  })

  it('opaque status bar on any other screen size: still env()', () => {
    for (const [screenH, fullInner] of [[932, 873], [956, 897], [852, 793], [900, 838], [912, 850]]) {
      expect(bottomInsetPx({ screenH, fullInner, sat: 0, sab: 34 })).toBeNull()
    }
  })

  it('page under a translucent status bar + a bottom band that holds the indicator: no inset', () => {
    expect(bottomInsetPx({ screenH: 874, fullInner: 812, sat: 62, sab: 34 })).toBe(0)
  })

  it('a band smaller than the inset removes only what it covers', () => {
    expect(bottomInsetPx({ screenH: 874, fullInner: 854, sat: 62, sab: 34 })).toBe(14)
  })

  it('page reaching the screen bottom: env()', () => {
    expect(bottomInsetPx({ screenH: 874, fullInner: 874, sat: 62, sab: 34 })).toBeNull()
  })

  it('no bottom inset to begin with (home-button phone, landscape iPad): env()', () => {
    expect(bottomInsetPx({ screenH: 667, fullInner: 647, sat: 20, sab: 0 })).toBeNull()
  })
})

/* ---- shell height across rotation (ScreenRecording 12-03, 402x874pt) ---- */
import { nextShell, type ShellState, type ShellInput } from './appViewport'

const P = { innerW: 402, screenH: 874 } // portrait, opaque status bar: inner 812
const L = { innerW: 874, screenH: 402 } // landscape
function run(steps: Array<Partial<ShellInput> & { innerW: number; innerH: number }>) {
  let st: ShellState = { fullByWidth: {} }
  let out = nextShell(st, { visible: steps[0].innerH, focused: false, screenH: 874, ...steps[0] })
  st = out.state
  for (const s of steps.slice(1)) {
    out = nextShell(st, { visible: s.innerH, focused: false, screenH: 874, ...s })
    st = out.state
  }
  return out
}

describe('nextShell', () => {
  it('portrait, keyboard down: the shell is exactly the visible height', () => {
    expect(run([{ ...P, innerH: 812 }]).h).toBe(812)
  })

  it('portrait -> landscape -> portrait never leaves the shell taller than the screen area', () => {
    // iOS fires orientationchange BEFORE innerHeight changes: the first
    // landscape measure still sees the portrait innerHeight/width.
    const toLand = run([
      { ...P, innerH: 812 },
      { ...P, innerH: 812, screenH: 402 }, // stale numbers, orientation flipped
      { ...L, innerH: 402 - 0 },
    ])
    expect(toLand.h).toBe(402)
    expect(toLand.bodyH).toBe(402)

    const back = run([
      { ...P, innerH: 812 },
      { ...L, innerH: 402 },
      { ...L, innerH: 402, screenH: 874 }, // stale landscape numbers
      { ...P, innerH: 812 },
    ])
    expect(back.h).toBe(812)
    expect(back.bodyH).toBe(812)
  })

  it('a launch-time innerHeight taller than the settled one does not stick (t=1s case)', () => {
    const out = run([
      { ...P, innerH: 874 }, // before the opaque status bar is applied
      { ...P, innerH: 812 },
    ])
    expect(out.h).toBe(812)
  })

  it('learned height is per width: a portrait height never sizes landscape', () => {
    const out = run([
      { ...P, innerH: 812 },
      { ...L, innerH: 380 }, // landscape settles a little shorter
    ])
    expect(out.h).toBe(380)
    expect(out.bodyH).toBeLessThanOrEqual(402)
  })

  it('keyboard up: app is the visible area above it', () => {
    const out = run([
      { ...P, innerH: 812 },
      { ...P, innerH: 812, visible: 480, focused: true },
    ])
    expect(out.keyboard).toBe(true)
    expect(out.h).toBe(480)
  })

  it('first keyboard of a launch that shrinks innerHeight too is still detected', () => {
    const out = run([
      { ...P, innerH: 812 },
      { ...P, innerH: 480, visible: 480, focused: true },
    ])
    expect(out.keyboard).toBe(true)
    expect(out.h).toBe(480)
  })

  it('keyboard gone but iOS slow to grow innerHeight: app returns to full height', () => {
    const out = run([
      { ...P, innerH: 812 },
      { ...P, innerH: 480, visible: 480, focused: true },
      { ...P, innerH: 480, visible: 480, focused: false },
    ])
    expect(out.keyboard).toBe(false)
    expect(out.h).toBe(812)
  })

  it('a rotation round trip, repeated, is stable', () => {
    const seq = [] as Array<Partial<ShellInput> & { innerW: number; innerH: number }>
    for (let i = 0; i < 3; i++) {
      seq.push({ ...P, innerH: 812 }, { ...P, innerH: 812, screenH: 402 }, { ...L, innerH: 402 },
        { ...L, innerH: 402, screenH: 874 }, { ...P, innerH: 812 })
    }
    expect(run(seq).h).toBe(812)
  })
})
