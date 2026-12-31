import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { ALL_PANES } from './panes'

/**
 * Every Settings rail row needs a route. The Desktop app row shipped
 * without one, so clicking it fell through to the catch-all and
 * bounced straight back to General. Reading the route table as
 * text keeps this test free of every pane's data fetching.
 */
describe('Settings routes', () => {
  const routes = readFileSync(resolve(__dirname, '../../AppRoutes.tsx'), 'utf8')

  it.each(ALL_PANES.map(p => [p.slug]))('rail row "%s" has a route', slug => {
    expect(routes).toContain(`path="${slug}"`)
  })
})
