import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { afterEach, expect, it } from 'vitest'

// The page a sign-in for the app ends on (neo/web/native_auth.py), on a browser
// that calls itself a Mac.
const JS = readFileSync(join(__dirname, '../../../neo/web/static/js/app-return.js'), 'utf8')
const touch = (n: number) => Object.defineProperty(navigator, 'maxTouchPoints', { value: n, configurable: true })
function run() {
  document.body.innerHTML = '<a data-app-href="neo-x://auth/complete?code=C" hidden>Go</a><div data-elsewhere hidden>No</div>'
  new Function(JS)()
  return { a: document.querySelector('a'), no: document.querySelector<HTMLElement>('[data-elsewhere]')! }
}
afterEach(() => { touch(0); document.body.innerHTML = '' })

it('an iPad gets the button', () => {
  touch(5)
  const { a, no } = run()
  expect(a?.getAttribute('href')).toBe('neo-x://auth/complete?code=C')
  expect(a?.hidden).toBe(false)
  expect(no.hidden).toBe(true)
})
it('a Mac is told where to finish and is not given the address', () => {
  touch(0)
  const { a, no } = run()
  expect(a).toBeNull()
  expect(no.hidden).toBe(false)
  expect(document.body.innerHTML).not.toContain('neo-x')
})
