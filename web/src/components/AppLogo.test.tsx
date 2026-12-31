import { expect, it } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { AppLogo, looksLikeMark } from './AppLogo'

const img = () => document.querySelector('img')

function loadAs(el: HTMLImageElement, w: number, h: number) {
  Object.defineProperty(el, 'naturalWidth', { value: w, configurable: true })
  Object.defineProperty(el, 'naturalHeight', { value: h, configurable: true })
  fireEvent.load(el)
}

it('shape gate matches the server: square-ish and at least 32px', () => {
  expect(looksLikeMark(64, 64)).toBe(true)
  expect(looksLikeMark(16, 16)).toBe(false)
  expect(looksLikeMark(250, 54)).toBe(false)
  expect(looksLikeMark(0, 0)).toBe(true)
})

it('renders the pipeline logo when there is no bundled one', () => {
  render(<AppLogo slug="readai" name="Read.AI" iconUrl="/api/logo/read.ai?v=2" />)
  expect(img()?.getAttribute('src')).toBe('/api/logo/read.ai?v=2')
})

it('a logo that fails to load falls through to a glyph, never a letter', () => {
  render(<AppLogo slug="readai" name="Read.AI" iconUrl="/api/logo/read.ai?v=2" />)
  fireEvent.error(img()!)
  expect(img()).toBeNull()
  const glyph = screen.getByTestId('app-logo-glyph')
  expect(glyph.querySelector('svg')).not.toBeNull()
  expect(glyph.textContent).toBe('')
})

it('a logo that loads as a speck or a wordmark is refused', () => {
  const { unmount } = render(<AppLogo slug="x" name="Xyz" iconUrl="/api/logo/x.com?v=2" />)
  loadAs(img()!, 16, 16)
  expect(screen.getByTestId('app-logo-glyph')).toBeTruthy()
  unmount()
  render(<AppLogo slug="x" name="Xyz" iconUrl="/api/logo/x.com?v=2" />)
  loadAs(img()!, 250, 54)
  expect(screen.getByTestId('app-logo-glyph')).toBeTruthy()
})

it('a good logo stays', () => {
  render(<AppLogo slug="x" name="Xyz" iconUrl="/api/logo/x.com?v=2" />)
  loadAs(img()!, 180, 180)
  expect(img()?.getAttribute('src')).toBe('/api/logo/x.com?v=2')
})

it('a failed bundled svg falls to the pipeline logo next', () => {
  render(<AppLogo slug="slack" name="Slack" iconUrl="/api/logo/slack.com?v=2" />)
  expect(img()?.getAttribute('src')).toMatch(/logos\/slack\.svg$/)
  fireEvent.error(img()!)
  expect(img()?.getAttribute('src')).toBe('/api/logo/slack.com?v=2')
})

it('no logo at all is a glyph', () => {
  render(<AppLogo slug="zz" name="Zz Unknown" />)
  expect(screen.getByTestId('app-logo-glyph').querySelector('svg')).not.toBeNull()
})
