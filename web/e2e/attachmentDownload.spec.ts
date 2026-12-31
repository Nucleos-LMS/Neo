import { test, expect, type Page, type Route } from '@playwright/test'
import { deflateSync } from 'node:zlib'

/* A THREAD ATTACHMENT CAN BE DOWNLOADED: an
 * attached photo opened in the viewer with no way to save it, and
 * right-click on it offered nothing either (Neo's link menu had replaced the
 * browser's). This drives the real TaskChatPage in Chromium and checks for a
 * real download event with the right name, from the viewer, from the
 * right-click menu, from the hover button and on a phone.
 *
 * DL_CHECK_DIR=<dir> also saves screenshots (the user-level check).
 */

const URL = 'http://127.0.0.1:5197/preview-shell.html?attachment'
const SHOTS = process.env.DL_CHECK_DIR

/** A 480x320 gradient PNG, so the photo is visible in screenshots. */
function png(w = 480, h = 320): Buffer {
  const crcTable = Array.from({ length: 256 }, (_, n) => {
    let c = n
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1
    return c >>> 0
  })
  const crc = (b: Buffer) => {
    let c = 0xffffffff
    for (const x of b) c = crcTable[(c ^ x) & 0xff] ^ (c >>> 8)
    return (c ^ 0xffffffff) >>> 0
  }
  const chunk = (type: string, data: Buffer) => {
    const len = Buffer.alloc(4); len.writeUInt32BE(data.length)
    const td = Buffer.concat([Buffer.from(type), data])
    const c = Buffer.alloc(4); c.writeUInt32BE(crc(td))
    return Buffer.concat([len, td, c])
  }
  const ihdr = Buffer.alloc(13)
  ihdr.writeUInt32BE(w, 0); ihdr.writeUInt32BE(h, 4)
  ihdr[8] = 8; ihdr[9] = 2 // 8-bit RGB
  const raw = Buffer.alloc((w * 3 + 1) * h)
  for (let y = 0; y < h; y++) {
    const row = y * (w * 3 + 1)
    for (let x = 0; x < w; x++) {
      raw[row + 1 + x * 3] = Math.round((x / w) * 255)
      raw[row + 2 + x * 3] = 120
      raw[row + 3 + x * 3] = Math.round((y / h) * 255)
    }
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr), chunk('IDAT', deflateSync(raw)), chunk('IEND', Buffer.alloc(0)),
  ])
}
const IMAGE = png()

/** What the server does (neo/web/routes/api.py): inline, or an attachment
 *  with the file's name when ?download=1. */
async function serveAttachments(page: Page) {
  await page.route('**/api/tasks/4201/attachments/**', (route: Route) => {
    const u = new globalThis.URL(route.request().url())
    const headers: Record<string, string> = {}
    if (u.searchParams.get('download') === '1') {
      headers['Content-Disposition'] = 'attachment; filename="IMG_6922.jpeg"'
    }
    return route.fulfill({ status: 200, contentType: 'image/png', body: IMAGE, headers })
  })
}

async function shot(page: Page, name: string) {
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/dl_check_${name}.png` })
}

/** Neo's inline image (the user's tile is the other <img> with that alt). */
const inlineImage = (page: Page) => page.locator('a > img[alt="IMG_6922.jpeg"].cursor-zoom-in')

function expectDownloadUrl(url: string) {
  expect(url).toContain('/api/tasks/4201/attachments/IMG_6922.jpeg?')
  expect(url).toContain('sig=stub.sig')
  expect(url).toContain('download=1')
}

test.describe('desktop', () => {
  test.use({ viewport: { width: 1280, height: 860 }, acceptDownloads: true })

  test('the viewer has a Download button that downloads the file', async ({ page }) => {
    await serveAttachments(page)
    await page.goto(URL)
    const img = inlineImage(page)
    await expect(img).toHaveJSProperty('complete', true)
    await img.click()
    const btn = page.getByTestId('lightbox-download')
    await expect(btn).toBeVisible()
    await expect(btn).toHaveText(/Download/)
    await shot(page, 'lightbox_desktop')
    const [dl] = await Promise.all([page.waitForEvent('download'), btn.click()])
    expect(dl.suggestedFilename()).toBe('IMG_6922.jpeg')
    expectDownloadUrl(dl.url())
    // Downloading does not close the viewer.
    await expect(page.getByRole('dialog')).toBeVisible()
  })

  test('the Download button is keyboard reachable', async ({ page }) => {
    await serveAttachments(page)
    await page.goto(URL)
    await inlineImage(page).click()
    const btn = page.getByTestId('lightbox-download')
    await btn.focus()
    await expect(btn).toBeFocused()
    const [dl] = await Promise.all([page.waitForEvent('download'), page.keyboard.press('Enter')])
    expect(dl.suggestedFilename()).toBe('IMG_6922.jpeg')
  })

  test('right-click on the image: the menu offers Download', async ({ page }) => {
    await serveAttachments(page)
    await page.goto(URL)
    const img = inlineImage(page)
    await expect(img).toHaveJSProperty('complete', true)
    await img.click({ button: 'right' })
    const item = page.getByTestId('link-menu-download')
    await expect(item).toBeVisible()
    await shot(page, 'rightclick_menu')
    const [dl] = await Promise.all([page.waitForEvent('download'), item.click()])
    expect(dl.suggestedFilename()).toBe('IMG_6922.jpeg')
    expectDownloadUrl(dl.url())
    await expect(page.getByTestId('link-menu')).toHaveCount(0)
  })

  test('right-click on the file link: the menu offers Download', async ({ page }) => {
    await serveAttachments(page)
    await page.goto(URL)
    await page.getByRole('link', { name: 'IMG_6922.jpeg', exact: true }).first().click({ button: 'right' })
    await expect(page.getByTestId('link-menu-download')).toBeVisible()
  })

  test('hovering the image shows a Download button', async ({ page }) => {
    await serveAttachments(page)
    await page.goto(URL)
    const img = inlineImage(page)
    await expect(img).toHaveJSProperty('complete', true)
    await img.hover()
    const hoverBtn = page.locator('.group\\/mdimg [data-testid="attachment-download"]')
    await expect(hoverBtn).toHaveCSS('opacity', '1')
    await shot(page, 'hover_download')
    const [dl] = await Promise.all([page.waitForEvent('download'), hoverBtn.click()])
    expect(dl.suggestedFilename()).toBe('IMG_6922.jpeg')
    expectDownloadUrl(dl.url())
  })
})

test.describe('phone', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, acceptDownloads: true })

  test('tap the photo, then the viewer Download button is on screen and tappable', async ({ page }) => {
    await serveAttachments(page)
    await page.goto(URL)
    const img = inlineImage(page)
    await expect(img).toHaveJSProperty('complete', true)
    await img.tap()
    const btn = page.getByTestId('lightbox-download')
    await expect(btn).toBeInViewport({ ratio: 1 })
    const box = (await btn.boundingBox())!
    expect(box.height).toBeGreaterThanOrEqual(32) // a finger-sized target
    await shot(page, 'lightbox_phone')
    const [dl] = await Promise.all([page.waitForEvent('download'), btn.tap()])
    expect(dl.suggestedFilename()).toBe('IMG_6922.jpeg')
    expectDownloadUrl(dl.url())
  })
})
