import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { setOwnHosts } from '../lib/ownOrigins'
import { Markdown } from './Markdown'

/* "Well why do these open on echo still?" — an agent wrote a published page
 * (/static/...) with the instance's OLD hostname. The old host is a legacy
 * alias of THIS app, so the link must render (and open) on the host the user
 * is on, not on the retired one. Hosts here are fixtures, never real ones. */

function hrefOf(md: string, text: string): string | null {
  render(<MemoryRouter initialEntries={['/tasks/1']}><Markdown text={md} /></MemoryRouter>)
  return screen.getByText(text).closest('a')?.getAttribute('href') ?? null
}

describe('links to a legacy host of this instance are rewritten to the current one', () => {
  beforeEach(() => {
    window.history.replaceState({}, '', '/app/tasks/1')
    setOwnHosts('https://new.example.org', ['old.example.org'])
  })
  afterEach(() => setOwnHosts('', []))

  it('a published /static/ page on the legacy host', () => {
    expect(hrefOf('[preview](https://old.example.org/static/site/a.html?v=2#top)', 'preview'))
      .toBe(`${window.location.origin}/static/site/a.html?v=2#top`)
  })

  it('an /api/ file on the legacy host (the old host does not forward APIs)', () => {
    expect(hrefOf('[pdf](https://old.example.org/api/tasks/1/attachments/a.pdf)', 'pdf'))
      .toBe(`${window.location.origin}/api/tasks/1/attachments/a.pdf`)
  })

  it('a bare legacy URL (autolinked) is rewritten too', () => {
    const want = `${window.location.origin}/static/x.html`
    expect(hrefOf('see https://old.example.org/static/x.html', 'https://old.example.org/static/x.html'))
      .toBe(want)
  })

  it('an app subdomain of the legacy host and outside sites are left alone', () => {
    expect(hrefOf('[app](https://my-app.apps.old.example.org/)', 'app')).toBe('https://my-app.apps.old.example.org/')
    expect(hrefOf('[out](https://www.example.com/static/a.html)', 'out')).toBe('https://www.example.com/static/a.html')
  })

  it('nothing configured: links are untouched', () => {
    setOwnHosts('', [])
    expect(hrefOf('[p](https://old.example.org/static/a.html)', 'p')).toBe('https://old.example.org/static/a.html')
  })
})
