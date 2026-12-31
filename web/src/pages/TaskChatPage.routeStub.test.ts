// Picking "continue in thread N" from the router
// prompt carried the text to N but left this empty thread behind, sitting in
// Open as "New conversation". Source pin (TaskChatPage has no render harness).
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { it, expect } from 'vitest'

const src = readFileSync(resolve(__dirname, 'TaskChatPage.tsx'), 'utf8')

it('continuing in another thread deletes the empty stub', () => {
  const start = src.indexOf('const continueInThread')
  expect(start).toBeGreaterThan(0)
  const body = src.slice(start, src.indexOf('const keepHere', start))
  expect(body).toMatch(/String\(n\)\) deleteTask\(taskNumber\)/)
  expect(body.indexOf('deleteTask')).toBeLessThan(body.indexOf('navigate('))
})

it('keep-here never deletes the thread', () => {
  const start = src.indexOf('const keepHere')
  const body = src.slice(start, src.indexOf('[handleSend]', start))
  expect(body).not.toMatch(/deleteTask/)
})
