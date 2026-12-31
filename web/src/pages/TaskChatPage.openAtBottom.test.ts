// (Avery: "why do threads open at the top?"). The hydration-pinning
// ResizeObserver watched `scroller.firstElementChild`, which became a
// zero-height decorative sticky layer (colour glows), so it never
// fired: cards hydrating after the open-time bottom jump pushed the newest
// message thousands of px down and the thread read as "opened at the top".
// Source pin (TaskChatPage has no render harness).
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { it, expect } from 'vitest'

const src = readFileSync(resolve(__dirname, 'TaskChatPage.tsx'), 'utf8')

it('hydration pinning observes the message column by ref, not firstElementChild', () => {
  expect(src).not.toMatch(/=\s*scroller\.firstElementChild/)
  expect(src).toMatch(/const content = threadColRef\.current/)
  expect(src).toMatch(/<div ref=\{threadColRef\}[^>]*>\s*\{\/\* Scroll-back affordance/)
})

it('pinning follows recorded intent, not a fixed px window after growth', () => {
  const start = src.indexOf('const content = threadColRef.current')
  const body = src.slice(start, src.indexOf('ro.observe(content)', start))
  expect(body).toMatch(/saved && !saved\.stick\) return/)
  expect(body).not.toMatch(/fromBottom < \d+/)
})
