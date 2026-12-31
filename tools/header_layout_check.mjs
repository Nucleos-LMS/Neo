// ============================================================================
// Objective layout check for the task header — renders the REAL compiled CSS
// at real phone widths and MEASURES overflow instead of eyeballing it.
//
//   node tools/header_layout_check.mjs [--shots]
//
// WHY THIS EXISTS. Three header layouts shipped in two days without anyone
// able to see them, and two were regressions: first the controls overlapped
// the meta row, then the fix cost the title half its width, then moving the
// controls onto the meta row overflowed the page and the whole app scrolled
// sideways. Every one of those is a MEASURABLE property — element overlap,
// title width, document scrollWidth — so it never needed to be a judgement
// call made from a screenshot after the fact.
//
// Reads the built CSS from web/dist (or --dist=<path>) so it checks
// exactly what deploys.
// ============================================================================
import { readFileSync, readdirSync, mkdirSync } from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const DATA = process.env.NEO_DATA || path.join(REPO, '.neo-data')
// Playwright comes from the repo's own browser-tools install (tools/browser).
const pwEntry = createRequire(path.join(REPO, 'tools', 'browser', 'package.json')).resolve('playwright')
const { chromium } = await import(pathToFileURL(pwEntry).href)

const args = process.argv.slice(2)
const distArg = args.find(a => a.startsWith('--dist='))
const DIST = distArg ? distArg.split('=')[1] : path.join(REPO, 'web', 'dist')
const SHOTS_DIR = path.join(DATA, 'layout-check', 'shots')
const SHOTS = args.includes('--shots')

const cssName = readdirSync(path.join(DIST, 'assets')).find(f => /^index-.*\.css$/.test(f))
if (!cssName) { console.error(`no built CSS in ${DIST}/assets`); process.exit(2) }
const css = readFileSync(path.join(DIST, 'assets', cssName), 'utf8')

// The header markup as the component renders it. Kept in sync by eye, but the
// CSS — where every one of the bugs lived — is the real article.
const header = ({ id = '2580', source = 'Web', status = 'working',
                  model = 'Opus 5', live = 'THINKING',
                  title = 'Example Thread With A Longish Title',
                  summary = 'Prep brief for the example intro call Fri 10:3…' } = {}) => `
<header class="glass-header border-b border-line px-4 pb-3 pt-3 sm:px-8">
  <div class="mx-auto flex max-w-[50rem] items-start gap-4">
    <span class="mt-0.5 flex h-10 w-10 shrink-0 items-center justify-center rounded-card bg-bubble text-[22px] leading-none">📓</span>
    <div class="flex-1 min-w-0">
      <div class="mb-1 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-2xs uppercase tracking-wide text-ink-muted tnum">
        <span class="font-mono">#${id}</span><span>·</span><span>${source}</span><span>·</span>
        <span id="statuspill" class="inline-flex shrink-0 items-center gap-1 rounded-pill bg-sand-soft px-2 py-1 text-[11px] font-medium normal-case tracking-normal text-ink">${status}</span>
      </div>
      <h1 id="title" class="truncate font-serif text-xl font-medium leading-tight text-ink">${title}</h1>
      <div class="mt-0.5 block max-w-full truncate text-left text-[13px] text-ink-soft">${summary}</div>
    </div>
    <div id="controls" class="flex shrink-0 items-center gap-1">
      <span id="model" class="inline-flex shrink-0 items-center gap-1 rounded-pill bg-bubble/70 px-2 py-1 text-[11px] font-medium text-ink-soft">⚙ ${model} ▾</span>
      <span id="live" class="mr-1 inline-flex shrink-0 items-center gap-1.5 rounded-pill bg-bubble/70 px-2 py-1 text-[11px] font-medium text-echo-deep">● ${live}</span>
    </div>
  </div>
</header>`

const WIDTHS = [
  { w: 320, name: 'iPhone SE' },
  { w: 390, name: 'iPhone 14/15' },
  { w: 430, name: 'iPhone Pro Max' },
  { w: 768, name: 'tablet' },
  { w: 1280, name: 'desktop' },
]

const browser = await chromium.launch()
let failures = 0
console.log(`css: ${cssName}\n`)
console.log('width  device            overflow  title_px  %of_col  overlap  verdict')
console.log('─'.repeat(74))

for (const { w, name } of WIDTHS) {
  const page = await browser.newPage({ viewport: { width: w, height: 800 },
                                       deviceScaleFactor: 2 })
  await page.setContent(
    `<!doctype html><html><head><meta name="viewport" content="width=device-width">
     <style>${css}</style></head><body class="bg-canvas">${header()}</body></html>`,
    { waitUntil: 'load' })

  const m = await page.evaluate(() => {
    const doc = document.documentElement
    const t = document.getElementById('title')
    const col = t.parentElement
    const ctrls = document.getElementById('controls')
    const pill = document.getElementById('statuspill')
    const rect = e => e.getBoundingClientRect()
    const a = rect(pill), b = rect(ctrls)
    return {
      overflow: doc.scrollWidth - doc.clientWidth,
      titleW: Math.round(rect(t).width),
      colW: Math.round(rect(col).width),
      truncated: t.scrollWidth > t.clientWidth + 1,
      // horizontal overlap between the status pill and the controls group
      overlap: Math.round(Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left))),
    }
  })

  const pct = Math.round((m.titleW / m.colW) * 100)
  const bad = m.overflow > 0 || m.overlap > 0
  if (bad) failures++
  console.log(
    `${String(w).padEnd(6)} ${name.padEnd(17)} ${String(m.overflow + 'px').padEnd(9)} ` +
    `${String(m.titleW).padEnd(9)} ${String(pct + '%').padEnd(8)} ${String(m.overlap + 'px').padEnd(8)} ` +
    (bad ? (m.overflow > 0 ? 'FAIL page scrolls sideways' : 'FAIL controls overlap') : 'ok' + (m.truncated ? ' (title truncated)' : '')))

  if (SHOTS) {
    mkdirSync(SHOTS_DIR, { recursive: true })
    await page.screenshot({ path: path.join(SHOTS_DIR, `header-${w}.png`) })
  }
  await page.close()
}
await browser.close()
console.log('─'.repeat(74))
console.log(failures ? `${failures} width(s) BROKEN` : 'all widths ok')
process.exit(failures ? 1 : 0)
