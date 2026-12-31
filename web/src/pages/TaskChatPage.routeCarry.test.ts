// While the "which thread?" picker was open, each new
// send replaced the held text, so "Continue #N" forwarded only the LAST reply.
// Source pin (TaskChatPage has no render harness).
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { it, expect } from 'vitest'

const src = readFileSync(resolve(__dirname, 'TaskChatPage.tsx'), 'utf8')

it('the picker accumulates every held message instead of replacing', () => {
  const start = src.indexOf('if (res.needs_disambiguation')
  const branch = src.slice(start, src.indexOf('return undefined', start))
  expect(branch).toMatch(/routeHeldRef\.current\s*\?/)
  expect(branch).toMatch(/setRoutePrompt\(\{\s*text:\s*held/)
  expect(branch).not.toMatch(/setRoutePrompt\(\{\s*text,/)
})

it('resolving the picker clears the held conversation', () => {
  for (const fn of ['continueInThread', 'keepHere']) {
    const i = src.indexOf(`const ${fn} = useCallback`)
    expect(src.slice(i, i + 300)).toMatch(/routeHeldRef\.current = ''/)
  }
})
