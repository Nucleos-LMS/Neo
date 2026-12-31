import { test, expect, type Page, type BrowserContext } from '@playwright/test'

/* ROTATION KEEPS THE THREAD WHERE IT WAS: rotating to the side and back must not
 * move the reader.
 *
 * A source-string test of TaskChatPage VIEWPORT REFLOW cannot catch this: the
 * iPhone shell shrinks to the screen a frame after the width changes, so the
 * scroll recorder can record "scrolled up" mid-rotation and stop the re-pin.
 * This drives the real page in a real browser and measures the scroll
 * position frame by frame.
 *
 * Modes:
 *  - browser: plain mobile Chromium.
 *  - iosPWA: initAppViewport's iOS home-screen path forced on (it gates on
 *    -webkit-touch-callout + navigator.standalone), so the shell height
 *    follows --app-vh exactly as on a real iPhone. This is the mode that
 *    reproduced the bug (454px off the bottom after every turn to landscape).
 *  - iosPWA+lag: also reports the OLD innerHeight for a few frames after the
 *    width changes, as iOS does ("orientationchange BEFORE innerHeight
 *    changes", appViewport.ts), then fires the late resize.
 * Chromium's scroll anchoring is switched off in every mode: iOS Safari has
 * none, and it would quietly compensate for a broken re-pin.
 */

const PORTRAIT = { width: 390, height: 844 }
const LANDSCAPE = { width: 844, height: 390 }
const URL = 'http://127.0.0.1:5197/preview-shell.html?long'
// "Immediately": the first frames after the rotation, no settle period.
const FRAMES_IMMEDIATE = 6 // ~100ms at 60fps
const FRAMES_WATCH = 30 // and it must STAY there (no late drift)

type Mode = 'browser' | 'iosPWA' | 'iosPWA+lag'

async function open(context: BrowserContext, mode: Mode): Promise<Page> {
  await context.addInitScript((m: string) => {
    // Count visualViewport resizes: appViewport re-measures the shell on
    // them, and the test asserts that path really ran during the rotations.
    const w = window as unknown as { __vvResizes: number }
    w.__vvResizes = 0
    window.visualViewport?.addEventListener('resize', () => { w.__vvResizes++ })
    addEventListener('DOMContentLoaded', () => {
      const s = document.createElement('style')
      s.textContent = '*{overflow-anchor:none !important}'
      document.head.appendChild(s)
    })
    if (m === 'browser') return
    const orig = CSS.supports.bind(CSS) as (...a: string[]) => boolean
    ;(CSS as unknown as { supports: (...a: string[]) => boolean }).supports = (...a: string[]) =>
      a[0] === '-webkit-touch-callout' ? true : orig(...a)
    Object.defineProperty(navigator, 'standalone', { get: () => true })
    if (m !== 'iosPWA+lag') return
    const desc =
      Object.getOwnPropertyDescriptor(window, 'innerHeight') ??
      Object.getOwnPropertyDescriptor(Window.prototype, 'innerHeight')!
    const real = () => desc.get!.call(window) as number
    let stale: number | null = null
    let lastW = 0
    let lastH = 0
    addEventListener('resize', () => {
      if (lastW && innerWidth !== lastW && stale == null) {
        stale = lastH
        let n = 0
        const f = () => {
          if (++n < 4) requestAnimationFrame(f)
          else { stale = null; dispatchEvent(new Event('resize')) }
        }
        requestAnimationFrame(f)
      }
      lastW = innerWidth
      lastH = real()
    }, true)
    addEventListener('DOMContentLoaded', () => { lastW = innerWidth; lastH = real() })
    Object.defineProperty(window, 'innerHeight', { configurable: true, get: () => stale ?? real() })
  }, mode)
  const page = await context.newPage()
  await page.goto(URL)
  await page.waitForSelector('[data-mid]')
  // Mark the thread's scroller (the element that actually scrolls the messages).
  await page.evaluate(() => {
    let e = document.querySelector<HTMLElement>('[data-mid]')
    while (e && !(/(auto|scroll)/.test(getComputedStyle(e).overflowY) && e.scrollHeight > e.clientHeight)) {
      e = e.parentElement
    }
    if (!e) throw new Error('no thread scroller')
    e.dataset.e2eScroller = '1'
  })
  return page
}

/** px between the bottom of the visible thread and the end of the thread. */
const fromBottom = (page: Page) =>
  page.evaluate(() => {
    const e = document.querySelector<HTMLElement>('[data-e2e-scroller]')!
    return Math.round(e.scrollHeight - e.scrollTop - e.clientHeight)
  })

/** Arm a per-frame recorder, rotate, and return the readings: one sample per
 *  animation frame starting with the first frame after the resize. */
async function rotateAndSample(
  page: Page,
  size: { width: number; height: number },
  read: 'bottom' | 'anchor',
  anchorMid?: string,
): Promise<number[]> {
  await page.evaluate(
    ({ frames, read, anchorMid }) => {
      const w = window as unknown as { __samples: number[]; __armed: boolean }
      w.__samples = []
      w.__armed = true
      const e = document.querySelector<HTMLElement>('[data-e2e-scroller]')!
      const startW = innerWidth
      const sample = () => {
        if (read === 'bottom') return Math.round(e.scrollHeight - e.scrollTop - e.clientHeight)
        const el = e.querySelector<HTMLElement>(`[data-mid="${CSS.escape(anchorMid!)}"]`)!
        return Math.round(el.getBoundingClientRect().top - e.getBoundingClientRect().top)
      }
      // Wait for the rotation to land (width changes), then sample every
      // frame. rAF callbacks run before that frame's layout, so the reading
      // is taken at the START of the next frame = what the user saw painted.
      const wait = () => {
        if (innerWidth === startW) { requestAnimationFrame(wait); return }
        let n = 0
        const tick = () => {
          w.__samples.push(sample())
          if (++n < frames) requestAnimationFrame(tick)
          else w.__armed = false
        }
        requestAnimationFrame(tick)
      }
      requestAnimationFrame(wait)
    },
    { frames: FRAMES_WATCH, read, anchorMid },
  )
  await page.setViewportSize(size)
  await page.waitForFunction(() => !(window as unknown as { __armed: boolean }).__armed)
  return page.evaluate(() => (window as unknown as { __samples: number[] }).__samples)
}

for (const mode of ['browser', 'iosPWA', 'iosPWA+lag'] as Mode[]) {
  test.describe(`rotation [${mode}]`, () => {
    test.use({ viewport: PORTRAIT, isMobile: true, hasTouch: true, deviceScaleFactor: 2 })

    test('at the bottom: stays pinned to the bottom through every rotation, immediately', async ({ context }) => {
      const page = await open(context, mode)
      await expect.poll(() => fromBottom(page)).toBeLessThanOrEqual(2)
      // A thread long enough that a bad landing is unmistakable.
      const sh = await page.evaluate(() => document.querySelector<HTMLElement>('[data-e2e-scroller]')!.scrollHeight)
      expect(sh).toBeGreaterThan(PORTRAIT.height * 4)
      for (const size of [LANDSCAPE, PORTRAIT, LANDSCAPE, PORTRAIT]) {
        const s = await rotateAndSample(page, size, 'bottom')
        const label = `${mode} -> ${size.width}x${size.height}, px from bottom per frame: ${s.join(',')}`
        // Within ~100ms of the rotation (no "scroll down for a second")...
        expect(Math.max(...s.slice(1, FRAMES_IMMEDIATE)), label).toBeLessThanOrEqual(2)
        // ...and it stays there.
        expect(Math.max(...s.slice(1)), label).toBeLessThanOrEqual(2)
      }
      const vv = await page.evaluate(() => (window as unknown as { __vvResizes: number }).__vvResizes)
      expect(vv, 'visualViewport resize events during the rotations').toBeGreaterThanOrEqual(4)
    })

    test('scrolled up: the message being read stays put through a rotation', async ({ context }) => {
      const page = await open(context, mode)
      await expect.poll(() => fromBottom(page)).toBeLessThanOrEqual(2)
      // Scroll up so message 20 is the top message being read (just under the
      // header band, where TaskChatPage's readAnchor picks its anchor).
      const mid = await page.evaluate(() => {
        const e = document.querySelector<HTMLElement>('[data-e2e-scroller]')!
        const el = [...e.querySelectorAll<HTMLElement>('[data-mid]')][20]
        e.scrollTop += el.getBoundingClientRect().top - e.getBoundingClientRect().top - 140
        return el.dataset.mid!
      })
      await page.waitForTimeout(150) // let the recorder note the position
      const before = await page.evaluate((m) => {
        const e = document.querySelector<HTMLElement>('[data-e2e-scroller]')!
        const el = e.querySelector<HTMLElement>(`[data-mid="${CSS.escape(m)}"]`)!
        return Math.round(el.getBoundingClientRect().top - e.getBoundingClientRect().top)
      }, mid)
      for (const size of [LANDSCAPE, PORTRAIT]) {
        const s = await rotateAndSample(page, size, 'anchor', mid)
        const label = `${mode} -> ${size.width}x${size.height}, msg ${mid} offset per frame (was ${before}): ${s.join(',')}`
        for (const v of s.slice(1)) expect(Math.abs(v - before), label).toBeLessThanOrEqual(4)
        expect(await fromBottom(page), label).toBeGreaterThan(200) // not yanked to the bottom
      }
    })
  })
}
