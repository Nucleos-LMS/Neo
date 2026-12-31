/* ASK NEO SHEET ON THE iOS KEYBOARD (Avery's screenshot): the sheet is
 * portalled to <body>, outside #root, and was `fixed inset-0`, so with the
 * keyboard up its composer sat behind the keyboard. On a phone it must take
 * the same box #root takes (top = --app-vv-top, height = --app-vh). jsdom has
 * no layout, so this pins the wiring; e2e/askNeoSheetKeyboard.spec.ts drives
 * it in a real browser with the keyboard simulated. */
import { afterEach, expect, it, vi } from 'vitest'
import { render, cleanup } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

vi.mock('../pages/TaskChatPage', () => ({
  TaskChatPage: () => <div data-testid="thread" />,
}))
import { TaskPanel } from './TaskPanel'

afterEach(cleanup)

const css = readFileSync(resolve(__dirname, '../styles/index.css'), 'utf8')
/** Declarations of the FIRST top-level block whose selector is exactly `sel`. */
function block(source: string, sel: string): string {
  const re = new RegExp(`(^|\\n)${sel.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*\\{([^}]*)\\}`)
  const m = source.match(re)
  if (!m) throw new Error(`no block for ${sel}`)
  return m[2]
}

it('the panel wrapper is the viewport-following box, not a bare inset-0', () => {
  render(
    <MemoryRouter>
      <TaskPanel taskNumber={4171} title="Ask Neo · Neo Usage" onClose={() => {}} />
    </MemoryRouter>,
  )
  const root = document.querySelector('[role="dialog"]') as HTMLElement
  expect(root.parentElement).toBe(document.body) // still portalled outside #root
  expect(root.classList.contains('task-panel-root')).toBe(true)
  // inset-0 pins the bottom to the layout viewport: behind the keyboard.
  expect(root.classList.contains('inset-0')).toBe(false)
  expect(root.className).not.toMatch(/(^|\s)(bottom-0|inset-y-0|h-full|h-screen)(\s|$)/)
})

it('on a phone it takes the visible area appViewport publishes (same vars as #root)', () => {
  const phone = block(css, '.task-panel-root')
  expect(phone).toMatch(/position:\s*fixed/)
  expect(phone).toMatch(/top:\s*var\(--app-vv-top,\s*0px\)/)
  expect(phone).toMatch(/height:\s*var\(--app-vh,\s*100%\)/)
  expect(phone).not.toMatch(/bottom:/) // a bottom would fight the height
  // #root uses the very same pair with the keyboard up.
  const kb = block(css, "  html[data-vp-keyboard='1'] #root")
  expect(kb).toMatch(/top:\s*var\(--app-vv-top/)
  expect(kb).toMatch(/height:\s*var\(--app-vh/)
})

it('desktop (sm:) is the whole window, as before', () => {
  const sm = css.match(/@media \(min-width: 640px\) \{\s*\.task-panel-root \{([^}]*)\}/)
  expect(sm).toBeTruthy()
  expect(sm![1]).toMatch(/top:\s*0/)
  expect(sm![1]).toMatch(/bottom:\s*0/)
  expect(sm![1]).toMatch(/height:\s*auto/)
})
