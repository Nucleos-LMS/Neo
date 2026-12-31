import { expect, it } from 'vitest'
import { Globe, PaintBrush, TestTube } from '@phosphor-icons/react'
import { autoIcon } from './appIcon'

it('never falls back to a letter (no app without an icon)', () => {
  for (const name of ['Zz Unknown', 'Qwerty', '', 'Relay', 'Product13', 'Acme Budget', 'Lime']) {
    const ic = autoIcon({ slug: name.toLowerCase().replace(/\s+/g, '_') || 'x', display_name: name })
    expect(ic.kind).toBe('glyph')
  }
})

it('the same app gets the same glyph every time', () => {
  const a = autoIcon({ slug: 'zz', display_name: 'Zz Unknown' })
  const b = autoIcon({ slug: 'zz', display_name: 'Zz Unknown' })
  expect(a).toEqual(b)
})

it('QA apps get a test tube, by name or by category', () => {
  const byName = autoIcon({ slug: 'qa_runner', display_name: 'QA Runner' })
  expect(byName.kind === 'glyph' && byName.Icon).toBe(TestTube)
  const byCat = autoIcon({ slug: 'zz', display_name: 'Zz', category: 'QA' })
  expect(byCat.kind === 'glyph' && byCat.Icon).toBe(TestTube)
  const notTest = autoIcon({ slug: 'latest', display_name: 'Latest' })
  expect(notTest.kind === 'glyph' && notTest.Icon).not.toBe(TestTube)
})

it('a website redesign is a website, not a design tool', () => {
  const ic = autoIcon({ slug: 'site_redesign', display_name: 'Product11 website (redesign)' })
  expect(ic.kind === 'glyph' && ic.Icon).not.toBe(PaintBrush)
  expect(ic.kind === 'glyph' && ic.Icon).toBe(Globe)
})

it('an old record with an icon that is no text still gets a glyph', () => {
  for (const icon of [['i'], 7, { a: 1 }, null]) {
    expect(autoIcon({ slug: 'zz', display_name: 'Zz', icon: icon as unknown as string }).kind).toBe('glyph')
  }
})
