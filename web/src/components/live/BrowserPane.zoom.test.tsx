import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

// Local pinch-zoom of the pane (Avery: "I can't zoom in
// on the pane anymore"). The frame is touch-none and the app viewport is
// user-scalable=no, so the pane zooms itself. Harness copied from
// BrowserPane.taps.test.tsx.
// The phone/iPad keyboard over the right-pane browser (P1b;
// Avery: "The keyboard covers everything. It doesn't scroll up
// high enough."). jsdom has no keyboard: a fake visualViewport plays it, the
// way iOS reports one (the visual viewport shrinks, the layout one does not).
// A fake socket plays the server.

vi.mock('../../lib/api', () => ({
  listVault: vi.fn(async () => ({ provisioned: true, entries: [] })),
  revealVaultEntry: vi.fn(),
  fetchVaultOtp: vi.fn(),
}))
vi.mock('../../hooks/usePins', () => ({
  usePins: () => ({
    pins: [{ task: 7, card_id: 'c1', pinned_at: 1, url: '/app/tasks/7', available: false,
      title: 'A pinned card', message: null }],
    pin: vi.fn(), unpin: vi.fn(), isPinned: () => false, refresh: vi.fn(),
  }),
}))

import { BrowserPane } from './BrowserPane'
import { closeBrowserPane } from '../../lib/browserPane'

class FakeWS {
  static last: FakeWS | null = null
  static OPEN = 1
  readyState = 1
  sent: Record<string, unknown>[] = []
  onopen: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  constructor() {
    FakeWS.last = this
  }
  send(s: string) {
    this.sent.push(JSON.parse(s))
  }
  close() {}
  emit(m: Record<string, unknown>) {
    act(() => this.onmessage?.({ data: JSON.stringify(m) }))
  }
}

const FULL = 1000
let vv: EventTarget & { height: number; offsetTop: number; width: number }

beforeEach(() => {
  localStorage.clear()
  vi.stubGlobal('WebSocket', FakeWS)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true, devices: [] }))))
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: FULL })
  vv = Object.assign(new EventTarget(), { height: FULL, offsetTop: 0, width: 800 })
  vi.stubGlobal('visualViewport', vv)
})
afterEach(() => {
  act(() => closeBrowserPane())
  cleanup()
  vi.unstubAllGlobals()
})

const URL_ = 'https://windows.cloud.microsoft/webclient/avd/x'

// The frame's untransformed box: 100px down, 800×1000 on screen. Like a real
// browser, getBoundingClientRect reflects the img's CSS transform — that is
// what makes a tap while zoomed land on the right remote pixel.
const BASE = { left: 0, top: 100, width: 800, height: 1000 }
function zoomOf(img: HTMLElement) {
  const m = /translate\((-?[\d.]+)px, (-?[\d.]+)px\) scale\(([\d.]+)\)/.exec(img.style.transform)
  return m ? { x: +m[1], y: +m[2], s: +m[3] } : { x: 0, y: 0, s: 1 }
}
function live(ws: FakeWS) {
  ws.emit({ t: 'ready', where: 'server', device: '', url: URL_, control: 'you' })
  ws.emit({ t: 'frame', data: 'AAAA' })
  const img = screen.getByAltText(/Live browser showing/) as HTMLImageElement
  img.getBoundingClientRect = () => {
    const z = zoomOf(img)
    const left = BASE.left + z.x, top = BASE.top + z.y
    const width = BASE.width * z.s, height = BASE.height * z.s
    return { left, top, width, height, right: left + width, bottom: top + height, x: left, y: top } as DOMRect
  }
  return img
}

async function openPane() {
  render(<BrowserPane task={7} url={URL_} onClose={() => {}} />)
  const ws = FakeWS.last!
  const img = live(ws)
  return { ws, img }
}

const pt = (x: number, y: number) => ({ clientX: x, clientY: y })
function tap(img: HTMLElement, x: number, y: number) {
  fireEvent.touchStart(img, { touches: [pt(x, y)] })
  fireEvent.touchEnd(img, { touches: [], changedTouches: [pt(x, y)] })
}
/** Two fingers around (cx, cy): d0 apart, spread to d1 apart (moved by dx, dy). */
function pinchOn(img: HTMLElement, cx: number, cy: number, d0: number, d1: number, dx = 0, dy = 0) {
  const a0 = pt(cx - d0 / 2, cy), b0 = pt(cx + d0 / 2, cy)
  fireEvent.touchStart(img, { touches: [a0] })
  fireEvent.touchStart(img, { touches: [a0, b0] })
  fireEvent.touchMove(img, { touches: [pt(cx + dx - d1 / 2, cy + dy), pt(cx + dx + d1 / 2, cy + dy)] })
  fireEvent.touchEnd(img, { touches: [pt(cx + dx - d1 / 2, cy + dy)] })
  fireEvent.touchEnd(img, { touches: [] })
}
const inputs = (ws: FakeWS) => ws.sent.filter(m => m.t === 'm' || m.t === 'wheel')
const downs = (ws: FakeWS) => ws.sent.filter(m => m.t === 'm' && m.a === 'down')

it('a two-finger pinch zooms the frame locally around the pinch and sends NOTHING to the page', async () => {
  const { ws, img } = await openPane()
  pinchOn(img, 400, 600, 100, 200)
  expect(zoomOf(img)).toEqual({ s: 2, x: -400, y: -500 })
  expect(img.style.transformOrigin).toBe('0 0')
  expect(inputs(ws)).toEqual([])
  expect(screen.getByLabelText('Fit').textContent).toBe('200%')
})

it('a tap while zoomed lands on the remote pixel that is under the finger', async () => {
  const { ws, img } = await openPane()
  pinchOn(img, 400, 600, 100, 200) // 2x around the frame's centre
  // the screen's top-left corner of the frame now shows the content at 25%/25%
  tap(img, 0, 100)
  // and the centre of the screen still shows the centre
  tap(img, 400, 600)
  const d = downs(ws)
  expect(d).toHaveLength(2)
  expect([d[0].nx, d[0].ny]).toEqual([0.25, 0.25])
  expect([d[1].nx, d[1].ny]).toEqual([0.5, 0.5])
})

it('a two-finger drag pans the zoomed frame, clamped so it never leaves a gap', async () => {
  const { ws, img } = await openPane()
  pinchOn(img, 400, 600, 100, 200)
  // pan right by 100 at constant spread
  pinchOn(img, 400, 600, 200, 200, 100, 0)
  expect(zoomOf(img)).toEqual({ s: 2, x: -300, y: -500 })
  // a huge pan stops at the frame's edge
  pinchOn(img, 400, 600, 200, 200, 5000, 5000)
  expect(zoomOf(img)).toEqual({ s: 2, x: 0, y: 0 })
  expect(inputs(ws)).toEqual([])
})

it('zoom is clamped to 1x..4x', async () => {
  const { img } = await openPane()
  pinchOn(img, 400, 600, 50, 1000)
  expect(zoomOf(img).s).toBe(4)
  pinchOn(img, 400, 600, 1000, 10)
  expect(img.style.transform).toBe('')
})

it('a two-finger double tap goes back to fit', async () => {
  const { ws, img } = await openPane()
  pinchOn(img, 400, 600, 100, 200)
  pinchOn(img, 400, 600, 200, 200)
  expect(zoomOf(img).s).toBe(2) // one two-finger tap alone does nothing
  pinchOn(img, 400, 600, 200, 200)
  expect(img.style.transform).toBe('')
  expect(inputs(ws)).toEqual([])
})

it('ctrl+wheel (trackpad pinch) zooms locally without sending input; a plain wheel still scrolls the page', async () => {
  const { ws, img } = await openPane()
  const ev = new WheelEvent('wheel', { deltaY: -100, ctrlKey: true, clientX: 400, clientY: 600, bubbles: true, cancelable: true })
  act(() => {
    img.dispatchEvent(ev)
  })
  expect(ev.defaultPrevented).toBe(true) // the browser must not zoom the whole app
  expect(zoomOf(img).s).toBeCloseTo(Math.E, 5)
  expect(inputs(ws)).toEqual([])
  // a long trackpad pinch stops at 4x
  act(() => {
    img.dispatchEvent(new WheelEvent('wheel', { deltaY: -5000, ctrlKey: true, clientX: 400, clientY: 600, bubbles: true }))
  })
  expect(zoomOf(img).s).toBe(4)
  fireEvent.wheel(img, { deltaY: 50, clientX: 400, clientY: 600 })
  const w = ws.sent.filter(m => m.t === 'wheel')
  expect(w).toHaveLength(1)
})

it('the toolbar zooms in, out and back to fit', async () => {
  const { ws, img } = await openPane()
  expect(screen.queryByLabelText('Fit')).toBeNull()
  expect((screen.getByLabelText('Zoom out') as HTMLButtonElement).disabled).toBe(true)
  fireEvent.click(screen.getByLabelText('Zoom in'))
  expect(zoomOf(img).s).toBe(1.5)
  fireEvent.click(screen.getByLabelText('Zoom in'))
  expect(zoomOf(img).s).toBe(2.25)
  fireEvent.click(screen.getByLabelText('Zoom out'))
  expect(zoomOf(img).s).toBe(1.5)
  fireEvent.click(screen.getByLabelText('Fit'))
  expect(img.style.transform).toBe('')
  expect(inputs(ws)).toEqual([])
})

it('a new frame keeps the zoom', async () => {
  const { ws, img } = await openPane()
  pinchOn(img, 400, 600, 100, 200)
  ws.emit({ t: 'frame', data: 'BBBB' })
  const again = screen.getByAltText(/Live browser showing/) as HTMLImageElement
  expect(again).toBe(img)
  expect(again.src).toContain('BBBB')
  expect(zoomOf(again)).toEqual({ s: 2, x: -400, y: -500 })
})

it('one finger is unchanged while zoomed: a drag scrolls the page, never zooms or clicks', async () => {
  const { ws, img } = await openPane()
  pinchOn(img, 400, 600, 100, 200)
  fireEvent.touchStart(img, { touches: [pt(400, 600)] })
  fireEvent.touchMove(img, { touches: [pt(400, 500)] })
  fireEvent.touchEnd(img, { touches: [] })
  const w = ws.sent.filter(m => m.t === 'wheel')
  expect(w).toHaveLength(1)
  expect(w[0].dy).toBeGreaterThan(0)
  expect(zoomOf(img).s).toBe(2) // one finger never zooms or pans
  expect(downs(ws)).toHaveLength(0)
})
