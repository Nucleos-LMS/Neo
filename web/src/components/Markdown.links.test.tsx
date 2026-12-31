import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { closeBrowserPane, getBrowserPane } from '../lib/browserPane'
import { setOwnHosts } from '../lib/ownOrigins'
import { Markdown } from './Markdown'

/* Avery: "the vault link is trying to open in a side
 * panel remote browser or separate browser but it should just open in Neo". */

// The router path a link under the app base lands on, for THIS build's base
// ('/app' in prod, '' under vitest). browserPane.test.ts pins the '/app' case.
const BASE = (import.meta.env.BASE_URL || '/').replace(/\/$/, '')
const inner = (p: string) => (BASE && p.startsWith(BASE) ? p.slice(BASE.length) : p)

function Where() {
  const loc = useLocation()
  return <p data-testid="where">{loc.pathname}{loc.search}{loc.hash}</p>
}

function setup(md: string) {
  return render(
    <MemoryRouter initialEntries={['/tasks/3936']}>
      <Routes><Route path="*" element={<><Where /><Markdown text={md} /></>} /></Routes>
    </MemoryRouter>,
  )
}

describe('message links to this app open IN Neo', () => {
  beforeEach(() => {
    closeBrowserPane()
    // The thread is open (so an outside link WOULD open the pane).
    window.history.replaceState({}, '', '/app/tasks/3936')
    setOwnHosts('https://new.example.org', ['old.example.org'])
  })
  afterEach(() => setOwnHosts('', []))

  it("a link to the instance's legacy host navigates in-app: no pane, no new tab", () => {
    setup('[vault](https://old.example.org/app/settings/vault/73#pw)')
    const a = screen.getByText('vault')
    const notCancelled = fireEvent.click(a)
    expect(notCancelled).toBe(false) // default (target=_blank) prevented
    expect(screen.getByTestId('where').textContent).toBe(inner('/app/settings/vault/73#pw'))
    expect(getBrowserPane()).toBeNull()
  })

  it('a same-origin /app link navigates in-app too', () => {
    setup(`[task](${window.location.origin}/app/tasks/12?x=1)`)
    expect(fireEvent.click(screen.getByText('task'))).toBe(false)
    expect(screen.getByTestId('where').textContent).toBe(inner('/app/tasks/12?x=1'))
    expect(getBrowserPane()).toBeNull()
  })

  it('modifier / middle click keeps the browser default', () => {
    setup('[vault](https://old.example.org/app/settings/vault/73)')
    const a = screen.getByText('vault')
    for (const mod of [{ metaKey: true }, { ctrlKey: true }, { shiftKey: true }, { altKey: true }, { button: 1 }]) {
      expect(fireEvent.click(a, mod)).toBe(true)
    }
    expect(screen.getByTestId('where').textContent).toBe('/tasks/3936')
    expect(getBrowserPane()).toBeNull()
  })

  it('an outside link still opens in the pane, exactly as before', () => {
    setup('[device login](https://login.example.com/device)')
    expect(fireEvent.click(screen.getByText('device login'))).toBe(false)
    expect(getBrowserPane()).toMatchObject({ task: 3936, url: 'https://login.example.com/device' })
    expect(screen.getByTestId('where').textContent).toBe('/tasks/3936')
  })

  it('a same-origin /api/ file keeps the browser default (new tab), no pane', () => {
    setup('[pdf](/api/tasks/3936/attachments/a.pdf)')
    expect(fireEvent.click(screen.getByText('pdf'))).toBe(true)
    expect(getBrowserPane()).toBeNull()
  })
})
