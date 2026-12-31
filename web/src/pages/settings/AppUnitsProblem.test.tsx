// @vitest-environment jsdom
import { expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { AppUnitsProblem } from './NeoUpdatesPane'

it('shows each app an update could not bring up to date', () => {
  const html = renderToStaticMarkup(<AppUnitsProblem text={'app one: a link\napp two: no space'} />)
  for (const t of ['app one: a link', 'app two: no space', 'keep an older protection', 'every hour']) expect(html).toContain(t)
})
