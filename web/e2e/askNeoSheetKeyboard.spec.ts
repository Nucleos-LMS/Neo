import { test, expect, type Page } from '@playwright/test'

/* ASK NEO SHEET ON THE iOS KEYBOARD.
 * The sheet (TaskPanel, portalled outside #root) kept its composer at the
 * layout-viewport bottom, behind the keyboard; and a wrapped draft was set in
 * a ~174px strip beside a bottom-aligned paperclip. This drives the real
 * sheet at iPhone size with initAppViewport's iOS home-screen path forced on,
 * and the keyboard simulated the way iOS reports it: visualViewport shrinks
 * by the keyboard height and pans (offsetTop). */

const KB = 336
const PAN = 120

async function open(page: Page) {
  await page.addInitScript(([kb, pan]: number[]) => {
    const orig = CSS.supports.bind(CSS) as (...a: string[]) => boolean
    ;(CSS as unknown as { supports: (...a: string[]) => boolean }).supports = (...a: string[]) =>
      a[0] === '-webkit-touch-callout' ? true : orig(...a)
    Object.defineProperty(navigator, 'standalone', { get: () => true })
    const w = window as unknown as { __kbUp: boolean }
    w.__kbUp = false
    const vv = window.visualViewport!
    const hd = Object.getOwnPropertyDescriptor(VisualViewport.prototype, 'height')!
    const td = Object.getOwnPropertyDescriptor(VisualViewport.prototype, 'offsetTop')!
    Object.defineProperty(vv, 'height', { get: () => (hd.get!.call(vv) as number) - (w.__kbUp ? kb : 0) })
    Object.defineProperty(vv, 'offsetTop', { get: () => (td.get!.call(vv) as number) + (w.__kbUp ? pan : 0) })
  }, [KB, PAN])
  await page.goto('http://127.0.0.1:5197/preview-shell.html?panel')
  await page.waitForSelector('.task-panel-sheet [data-composer-input]')
}

const composerBox = (page: Page) =>
  page.evaluate(() => {
    const ta = document.querySelector('.task-panel-sheet [data-composer-input]') as HTMLElement
    const row = ta.closest('[data-composer-row]') as HTMLElement
    const clip = row.querySelector('button[aria-label="Attach a file"]') as HTMLElement
    const r = row.getBoundingClientRect()
    return {
      top: r.top, bottom: r.bottom, left: r.left,
      textLeft: ta.getBoundingClientRect().left,
      textW: ta.getBoundingClientRect().width,
      clipRight: clip.getBoundingClientRect().right,
      vvTop: window.visualViewport!.offsetTop,
      vvBottom: window.visualViewport!.offsetTop + window.visualViewport!.height,
    }
  })

test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true })

test('keyboard up: the sheet composer sits in the visible area, on the keyboard', async ({ page }) => {
  await open(page)
  const ta = page.locator('.task-panel-sheet [data-composer-input]')
  await ta.focus()
  await page.evaluate(() => {
    ;(window as unknown as { __kbUp: boolean }).__kbUp = true
    window.visualViewport!.dispatchEvent(new Event('resize'))
  })
  await expect.poll(() => page.evaluate(() => document.documentElement.dataset.vpKeyboard)).toBe('1')
  await page.waitForTimeout(300)
  const b = await composerBox(page)
  expect(b.top).toBeGreaterThanOrEqual(b.vvTop)
  expect(b.bottom).toBeLessThanOrEqual(b.vvBottom + 0.5)
  // ON the keyboard, not floating mid-screen.
  expect(b.vvBottom - b.bottom).toBeLessThan(40)
})

test('a wrapped draft starts at the left edge, full width, controls underneath', async ({ page }) => {
  await open(page)
  const ta = page.locator('.task-panel-sheet [data-composer-input]')
  await ta.fill('Short')
  let b = await composerBox(page)
  expect(b.textLeft).toBeGreaterThan(b.clipRight) // one row: text after the clip
  await ta.fill("A long sample message that has to wrap onto two lines in this box at the width of a phone.")
  await expect.poll(async () => (await composerBox(page)).textW).toBeGreaterThan(300)
  b = await composerBox(page)
  expect(b.textLeft - b.left).toBeLessThan(20) // no blank column left of the text
})
