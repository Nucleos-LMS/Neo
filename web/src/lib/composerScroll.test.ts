import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { COMPOSER_MAX_PX, STACK_MAX_ROW_PX, fitComposer, shouldStack } from './composerScroll'

// jsdom has no layout: model a box whose scrollHeight is its content plus
// its bottom padding, and whose scrollTop clamps at scrollHeight - height.
const css = document.createElement('style')
css.textContent = 'textarea { padding-bottom: 6px }'
document.head.appendChild(css)

function box(content: number) {
  const el = document.createElement('textarea')
  let top = 0
  Object.defineProperty(el, 'scrollHeight', {
    get: () => content + (parseFloat(el.style.paddingBottom) || 6),
  })
  Object.defineProperty(el, 'scrollTop', {
    get: () => top,
    set: (v: number) => {
      const h = parseFloat(el.style.height) || 0
      top = Math.max(0, Math.min(v, el.scrollHeight - h))
    },
  })
  document.body.appendChild(el)
  return el
}
function overlay(content: number, height: () => number) {
  const g = document.createElement('div')
  let top = 0
  Object.defineProperty(g, 'scrollHeight', { get: () => content + 6 })
  Object.defineProperty(g, 'scrollTop', {
    get: () => top,
    set: (v: number) => { top = Math.max(0, Math.min(v, content + 6 - height())) },
  })
  return g
}

describe('fitComposer', () => {
  it('scrolls to the newest live words even when only the overlay holds them', () => {
    // Hands-free: committed buffer is one line, the live utterance is 400px.
    const el = box(24)
    const g = overlay(400, () => parseFloat(el.style.height))
    fitComposer(el, g, { follow: true })
    expect(parseFloat(el.style.height)).toBe(COMPOSER_MAX_PX)
    // The overlay is scrolled to its own bottom, and the textarea with it.
    expect(g.scrollTop).toBe(406 - COMPOSER_MAX_PX)
    expect(el.scrollTop).toBe(g.scrollTop)
  })

  it('adds no padding when the overlay fits in the textarea', () => {
    const el = box(300)
    const g = overlay(300, () => parseFloat(el.style.height))
    fitComposer(el, g, { follow: true })
    expect(el.style.paddingBottom).toBe('')
    expect(el.scrollTop).toBe(306 - COMPOSER_MAX_PX)
  })

  it('does not jump the caret area while the user types (follow=false)', () => {
    const el = box(24)
    const g = overlay(400, () => parseFloat(el.style.height))
    fitComposer(el, g, { follow: false })
    expect(el.scrollTop).toBe(0)
  })

  it('Composer follows the overlay for live words AND the processing hint', () => {
    const src = readFileSync(resolve(__dirname, '../components/Composer.tsx'), 'utf8')
    expect(src).toMatch(/fitComposer\(el, ghostRef\.current/)
    expect(src).toMatch(/\[shown, ghost, voiceHint(, stacked)?\]/)
  })
})

describe('shouldStack (wrapped text gets its own full-width row on a phone)', () => {
  const one = { hasText: true, rowW: 358, naturalH: 44, padY: 12, lineH: 24.4 }
  const wrapped = { ...one, naturalH: 61 } // two lines

  it('stays one row for a single line, and for an empty draft', () => {
    expect(shouldStack(false, one)).toBe(false)
    expect(shouldStack(false, { ...wrapped, hasText: false })).toBe(false)
  })
  it('stacks once the text wraps on a phone-width composer', () => {
    expect(shouldStack(false, wrapped)).toBe(true)
  })
  it('is sticky until the draft is cleared (no flip-flop as the wider box re-fits it)', () => {
    expect(shouldStack(true, one)).toBe(true)
    expect(shouldStack(true, { ...one, hasText: false })).toBe(false)
  })
  it('never stacks a wide (desktop thread) composer, or an unmeasured one', () => {
    expect(shouldStack(false, { ...wrapped, rowW: STACK_MAX_ROW_PX })).toBe(false)
    expect(shouldStack(true, { ...wrapped, rowW: 800 })).toBe(false)
    expect(shouldStack(false, { ...wrapped, rowW: 0 })).toBe(false)
  })
})
