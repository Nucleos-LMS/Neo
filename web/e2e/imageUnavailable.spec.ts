import { test, expect, type Page, type Route } from '@playwright/test'
import { deflateSync } from 'node:zlib'

/* "IMAGE UNAVAILABLE" ONLY OVER A FILE THAT IS REALLY MISSING.
 * After the fallback shipped, a long thread scrolled fast on a
 * phone showed "Image unavailable: lead_phone_top.png". That link pointed at
 * another task (a real 404), but nothing stopped the note from standing over
 * a file that exists after one failed request, and the note did not say which
 * task the link pointed at. This drives the real TaskChatPage in Chromium at
 * phone width, plays the server (lazy images, a 404, a wrong-task 404, a file
 * whose first request fails), scrolls the whole thread fast both ways, and
 * checks every image's final state.
 *
 * IMG_CHECK_DIR=<dir> also saves screenshots (the user-level check).
 */

const URL = 'http://127.0.0.1:5197/preview-shell.html?gallery'
const SHOTS = process.env.IMG_CHECK_DIR

function png(w = 360, h = 220, tint = 120): Buffer {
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
  ihdr[8] = 8; ihdr[9] = 2
  const raw = Buffer.alloc((w * 3 + 1) * h)
  for (let y = 0; y < h; y++) {
    const row = y * (w * 3 + 1)
    for (let x = 0; x < w; x++) {
      raw[row + 1 + x * 3] = Math.round((x / w) * 255)
      raw[row + 2 + x * 3] = tint
      raw[row + 3 + x * 3] = Math.round((y / h) * 255)
    }
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr), chunk('IDAT', deflateSync(raw)), chunk('IEND', Buffer.alloc(0)),
  ])
}
const IMAGE = png()
const LEAD = png(360, 220, 220)

/** The server: 404 for files never saved and for anything under an earlier task;
 *  flaky.png fails its FIRST image request (a 503, as a dropped or cancelled
 *  load would) and is served after that. */
async function playServer(page: Page) {
  const log: { method: string; path: string; status: number }[] = []
  let flakyGets = 0
  await page.route('**/api/tasks/*/attachments/**', async (route: Route) => {
    const req = route.request()
    const path = new globalThis.URL(req.url()).pathname
    const name = path.split('/').pop()!
    let status = 200
    if (path.includes('/tasks/4248/') || /^hv_(phone|desk)\.png$/.test(name)) status = 404
    else if (name === 'flaky.png' && req.method() === 'GET' && flakyGets++ === 0) status = 503
    log.push({ method: req.method(), path, status })
    if (status !== 200) return route.fulfill({ status, contentType: 'application/json', body: '{"detail":"Not Found"}' })
    return route.fulfill({ status, contentType: 'image/png', body: name === 'lead_phone_top.png' ? LEAD : IMAGE })
  })
  return log
}

async function open(page: Page) {
  await page.goto(URL)
  // The app's URL for this thread, so a link into another task is named.
  await page.evaluate(() => history.replaceState(null, '', '/app/tasks/4201'))
  await page.waitForSelector('[data-mid]')
  await page.evaluate(() => {
    let e = document.querySelector<HTMLElement>('[data-mid]')
    while (e && !(/(auto|scroll)/.test(getComputedStyle(e).overflowY) && e.scrollHeight > e.clientHeight)) e = e.parentElement
    if (!e) throw new Error('no thread scroller')
    e.dataset.e2eScroller = '1'
  })
}

/** Fling to the top in big fast steps (no waiting for images), then back. */
async function scrollFast(page: Page) {
  for (const dir of [-1, 1, -1]) {
    for (let i = 0; i < 40; i++) {
      const moved = await page.evaluate(d => {
        const e = document.querySelector<HTMLElement>('[data-e2e-scroller]')!
        const before = e.scrollTop
        e.scrollTop += d * 1400
        return e.scrollTop !== before
      }, dir)
      await page.waitForTimeout(16)
      if (!moved) break
    }
  }
}

/** Bring one message into view and let its images settle. */
async function show(page: Page, mid: number) {
  await page.evaluate(m => {
    const e = document.querySelector<HTMLElement>('[data-e2e-scroller]')!
    const el = document.querySelector<HTMLElement>(`[data-mid="${m}"]`)!
    e.scrollTop += el.getBoundingClientRect().top - e.getBoundingClientRect().top - 420
  }, mid)
  await page.waitForTimeout(450)
}

/** A screenshot of just these messages (the thread's own pixels). */
async function shoot(page: Page, mids: number[], path: string) {
  const boxes = await Promise.all(mids.map(m => page.locator(`[data-mid="${m}"]`).boundingBox()))
  const b = boxes.filter(Boolean) as { x: number; y: number; width: number; height: number }[]
  const y = Math.min(...b.map(r => r.y)), bottom = Math.max(...b.map(r => r.y + r.height))
  await page.screenshot({ path, clip: { x: 0, y: Math.max(0, y - 8), width: 390, height: Math.min(844, bottom - y + 16) } })
}

async function state(page: Page, mid: number) {
  return page.evaluate(m => {
    const el = document.querySelector<HTMLElement>(`[data-mid="${m}"]`)!
    return {
      notes: Array.from(el.querySelectorAll('[data-testid="md-image-missing"]')).map(n => n.textContent),
      imgs: Array.from(el.querySelectorAll('img')).filter(i => i.src.includes('/attachments/'))
        .map(i => ({ src: new URL(i.src).pathname.split('/').pop(), ok: i.complete && i.naturalWidth > 0 })),
    }
  }, mid)
}

test.describe('Image unavailable only for a confirmed missing file', () => {
  test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, deviceScaleFactor: 2 })

  test('fast scroll through a long image thread on a phone', async ({ page }) => {
    const log = await playServer(page)
    await open(page)
    await scrollFast(page)

    // Every message, top to bottom: each image either rendered or is a real 404.
    const mids = await page.evaluate(() => Array.from(document.querySelectorAll('[data-mid]')).map(e => Number(e.getAttribute('data-mid'))))
    expect(mids.length).toBeGreaterThan(40)
    const allNotes: string[] = []
    for (const m of mids) {
      await show(page, m)
      const s = await state(page, m)
      allNotes.push(...(s.notes as string[]))
      for (const img of s.imgs) expect(img, `message ${m}`).toMatchObject({ ok: true })
    }
    expect(allNotes.sort()).toEqual([
      'Image unavailable: hv_desk.png',
      'Image unavailable: hv_phone.png',
      'Image unavailable: lead_phone_top.png (task 4248)',
    ])

    // The file that exists renders; the wrong-task link names its task.
    await show(page, 3)
    if (SHOTS) await shoot(page, [3, 4], `${SHOTS}/after_lead_phone_top.png`)
    await show(page, 4)
    expect((await state(page, 4)).imgs).toEqual([{ src: 'lead_phone_top.png', ok: true }])
    // The real 404s still say so.
    await show(page, 7)
    expect((await state(page, 7)).notes).toEqual(['Image unavailable: hv_phone.png', 'Image unavailable: hv_desk.png'])
    if (SHOTS) await shoot(page, [7], `${SHOTS}/after_hv_phone.png`)
    // flaky.png failed once (503), was retried, and rendered.
    await show(page, 11)
    expect((await state(page, 11)).imgs).toEqual([{ src: 'flaky.png', ok: true }])
    if (SHOTS) await shoot(page, [11], `${SHOTS}/after_flaky.png`)
    expect(log.filter(r => r.path.endsWith('/flaky.png')).map(r => `${r.method} ${r.status}`)[0]).toBe('GET 503')
    // Only failed images were probed, and with HEAD.
    const heads = [...new Set(log.filter(r => r.method === 'HEAD').map(r => r.path.split('/').slice(-3).join('/')))].sort()
    expect(heads).toEqual(expect.arrayContaining(['4201/attachments/hv_phone.png', '4248/attachments/lead_phone_top.png']))
    expect(heads.every(h => /hv_|4248|flaky/.test(h))).toBe(true)
  })
})
