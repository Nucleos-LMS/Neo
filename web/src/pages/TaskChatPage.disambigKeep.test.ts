// A first message in a new thread hit the router's
// "where does this belong?" prompt; that branch re-armed the leave-cleanup, so
// navigating away DELETEd the thread and the never-stored message was lost.
// Source pin (TaskChatPage has no render harness): the disambiguation branch
// must never put the thread back into "empty, auto-delete on leave" state.
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { it, expect } from 'vitest'

const src = readFileSync(resolve(__dirname, 'TaskChatPage.tsx'), 'utf8')

it('the router disambiguation branch never re-arms auto-delete', () => {
  const start = src.indexOf('if (res.needs_disambiguation')
  expect(start).toBeGreaterThan(0)
  const branch = src.slice(start, src.indexOf('return undefined', start))
  expect(branch).not.toMatch(/emptyNewRef\.current\s*=\s*true/)
  expect(branch).not.toMatch(/sentRef\.current\s*=\s*false/)
})

it('the poll keeps the header title/summary live', () => {
  expect(src).toMatch(/page\.title\s*\?\?\s*prev\.title/)
})
