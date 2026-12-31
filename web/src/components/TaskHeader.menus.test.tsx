/* On a phone the thread header's menus ran off the bottom of the
 * screen, so their last rows (Runtime) could not be reached. Each menu is
 * capped to the room under its button and scrolls inside itself. */
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const getModels = vi.fn()
const insets = { top: 0, bottom: 0 }
vi.mock('../lib/api', async (orig) => ({
  ...await orig<typeof import('../lib/api')>(), getModels: () => getModels(),
}))
vi.mock('../lib/appViewport', async (orig) => ({
  ...await orig<typeof import('../lib/appViewport')>(), safeAreaInsets: () => insets,
}))
import { menuAnchor } from '../lib/visibleArea'
import { ModelSelect } from './ModelMenu'
import { TaskHeader } from './TaskHeader'

const models = [{ id: '', label: 'Opus 5.6', sub: 'Default' }, { id: 'old', label: 'Old', legacy: true }]
const realInner = window.innerHeight
const screenOf = (height: number, bottom = 0) => {
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: height })
  insets.bottom = bottom
}
/** Every element reports a box whose bottom edge is at `bottom`. */
let buttonBottom = 96
beforeEach(() => {
  buttonBottom = 96
  screenOf(667, 34)
  getModels.mockResolvedValue({ models, labels: {} })
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(() =>
    new DOMRect(300, buttonBottom - 36, 36, 36))
})
afterEach(() => {
  screenOf(realInner)
  delete document.documentElement.dataset.vpKeyboard
  vi.unstubAllGlobals()
})

const onToggleSelfDriving = vi.fn()
const header = () => render(
  <MemoryRouter>
    <TaskHeader taskNumber={7} title="t" onChangeModel={() => {}} onChangeRuntime={() => {}}
      onToggleSelfDriving={onToggleSelfDriving} />
  </MemoryRouter>)
const openModel = async () => {
  header()
  fireEvent.click(await screen.findByRole('button', { name: /^Model: Opus 5\.6/ }))
  return screen.getByRole('menu', { name: 'Model' })
}
const openModes = () => {
  header()
  fireEvent.contextMenu(screen.getByRole('button', { name: 'Autopilot' }))
  return screen.getByRole('menu')
}
const scrolls = (el: HTMLElement) => {
  expect(el.className).toContain('overflow-y-auto')
  expect(el.className).toContain('overscroll-contain')
  expect(el.className).not.toContain('overflow-hidden')
}

it('the model menu ends above the home bar and scrolls', async () => {
  const menu = await openModel()
  expect(screen.getByText('Neo loop')).toBeInTheDocument()
  expect(menu.style.top).toBe('100px')
  expect(menu.style.maxHeight).toBe(`${667 - 34 - 8 - 100}px`)
  scrolls(menu)
})

it('scrolling the model menu keeps it open, scrolling the page closes it', async () => {
  const menu = await openModel()
  fireEvent.scroll(menu)
  expect(menu).toBeInTheDocument()
  fireEvent.scroll(document.body)
  expect(menu).not.toBeInTheDocument()
})

it('the autopilot mode menu has the same cap and scrolls', () => {
  const menu = openModes()
  expect(menu.style.maxHeight).toBe(`${667 - 34 - 8 - 100}px`)
  scrolls(menu)
})

it('no scroll closes the mode menu; a page scroll re-anchors it, a tap outside closes it', () => {
  const menu = openModes()
  fireEvent.scroll(menu)
  expect(menu).toBeInTheDocument()
  buttonBottom = 76
  fireEvent.scroll(document.body)
  expect(menu.style.top).toBe('80px')
  expect(menu.style.maxHeight).toBe(`${667 - 34 - 8 - 80}px`)
  fireEvent.mouseDown(document.body)
  expect(menu).not.toBeInTheDocument()
})

it('a refused change shows its notice inside the same cap', async () => {
  onToggleSelfDriving.mockRejectedValueOnce(new Error('No paired device'))
  header()
  fireEvent.click(screen.getByRole('button', { name: 'Autopilot' }))
  fireEvent.click(screen.getByRole('button', { name: 'Start autopilot' }))
  fireEvent.mouseDown(document.body)   // the notice waits for the panel to close
  const notice = await screen.findByText('No paired device')
  expect(notice.style.maxHeight).toBe(`${667 - 34 - 8 - 100}px`)
  scrolls(notice)
})

it('the Settings select leaves the home bar clear too', () => {
  render(<ModelSelect ariaLabel="M" options={models} value="" onChange={() => {}} />)
  fireEvent.click(screen.getByRole('button', { name: /^M:/ }))
  expect(screen.getByRole('menu').style.maxHeight).toBe(`${667 - 34 - 8 - 100}px`)
})

it('a screen too short for the menu moves it up instead of squeezing it', () => {
  screenOf(280, 21)
  buttonBottom = 200
  expect(menuAnchor(document.createElement('button')))
    .toMatchObject({ top: 280 - 21 - 8 - 160, maxHeight: 160 })
})

it('with the keyboard up the menu ends above the keyboard', () => {
  document.documentElement.dataset.vpKeyboard = '1'
  vi.stubGlobal('visualViewport', { offsetTop: 20, height: 400 })
  expect(menuAnchor(document.createElement('button')).maxHeight).toBe(420 - 8 - 100)
})

it('the keyboard raised BEFORE a field has focus still ends the menu above it', () => {
  // vpKeyboard unset and nothing focused: only the shrunken visual viewport says so.
  vi.stubGlobal('visualViewport', { offsetTop: 100, height: 331 })
  expect(menuAnchor(document.createElement('button')))
    .toMatchObject({ top: 108, maxHeight: 100 + 331 - 8 - 108 })
})
