/* Ask Neo on the app page: a docked thread bound to app + viewer,
 * and the app may ask for it via postMessage — from its own frame and origin
 * only, prefilled and never sent. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import * as api from '../lib/api'

vi.mock('../components/TaskPanel', () => ({
  TASK_PANEL_CLEARANCE: 'with-panel',
  TaskPanel: (p: { taskNumber: number; title: string }) => (
    <aside data-testid="ask-panel">{p.title} #{p.taskNumber}</aside>
  ),
}))
import { AppPage } from './AppPage'

const URL_ = 'https://acme.apps.example.com/t/TOK/'
let ask: ReturnType<typeof vi.fn>

beforeEach(() => {
  localStorage.clear()
  vi.spyOn(api, 'mintAppUrl').mockResolvedValue({ url: URL_ } as never)
  vi.spyOn(api, 'listOrgApps').mockResolvedValue([
    { slug: 'acme', display_name: 'Acme', kind: 'app' },
  ] as never)
  ask = vi.spyOn(api, 'askNeoAboutApp').mockResolvedValue(
    { ok: true, slug: 'acme', task_number: 77, created: true, url: '/tasks/77' }) as never
})
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

const page = async () => {
  await act(async () => {
    render(
      <MemoryRouter initialEntries={['/apps/acme']}>
        <Routes><Route path="/apps/:slug" element={<AppPage />} /></Routes>
      </MemoryRouter>,
    )
  })
}
const frame = () => document.querySelector('iframe') as HTMLIFrameElement
const post = async (data: unknown, origin = 'https://acme.apps.example.com', source?: unknown) => {
  await act(async () => {
    window.dispatchEvent(new MessageEvent('message', {
      data, origin, source: (source ?? frame().contentWindow) as Window,
    }))
  })
}

it('the Ask Neo button opens the bound thread docked beside the app, and toggles closed', async () => {
  await page()
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Ask Neo about Acme' })) })
  expect(ask).toHaveBeenCalledWith('acme')
  expect(screen.getByTestId('ask-panel').textContent).toContain('Ask Neo · Acme #77')
  expect(frame()).toBeTruthy() // non-modal: the app stays on screen
  fireEvent.click(screen.getByRole('button', { name: 'Close Ask Neo' }))
  expect(screen.queryByTestId('ask-panel')).toBeNull()
})

it("the app's own frame can open the panel with a prefilled question", async () => {
  await page()
  await post({ type: 'neo:ask', text: 'what does the red badge mean?' })
  expect(screen.getByTestId('ask-panel')).toBeTruthy()
  expect(localStorage.getItem('echo-compose:task-77')).toBe('what does the red badge mean?')
})

it('ignores neo:ask from another origin or another window', async () => {
  await page()
  await post({ type: 'neo:ask', text: 'x' }, 'https://evil.apps.example.com')
  await post({ type: 'neo:ask', text: 'x' }, 'https://acme.apps.example.com', window)
  expect(ask).not.toHaveBeenCalled()
  expect(screen.queryByTestId('ask-panel')).toBeNull()
})

// On a phone, closing an Ask sheet the app had opened with a
// prefilled question left TWO stacked copies of the app. The iframe was keyed
// by the launch nonce (1 after the first launch) and its sibling TaskPanel by
// ask.key (1 after the first prefilled ask): two siblings with the same key.
// React's keyed reconcile lost the old iframe fiber from its map on close, so
// it appended a fresh iframe and never removed the old one. The same
// collision is what reloaded the app when the sheet opened or closed.
it('opening and closing a prefilled Ask keeps exactly ONE app frame, and never reloads it', async () => {
  await page()
  const first = frame()
  expect(document.querySelectorAll('iframe')).toHaveLength(1)
  await post({ type: 'neo:ask', text: 'what does the red badge mean?' })
  expect(screen.getByTestId('ask-panel')).toBeTruthy()
  expect(document.querySelectorAll('iframe')).toHaveLength(1)
  expect(frame()).toBe(first) // opening the sheet does not reload the app
  // a second prefilled ask bumps the panel key; still one untouched frame
  await post({ type: 'neo:ask', text: 'and the blue one?' })
  expect(document.querySelectorAll('iframe')).toHaveLength(1)
  expect(frame()).toBe(first)
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Close Ask Neo' })) })
  expect(screen.queryByTestId('ask-panel')).toBeNull()
  expect(document.querySelectorAll('iframe')).toHaveLength(1)
  expect(frame()).toBe(first) // closing it does not reload the app either
  // reopen after close: ask.key restarts at 1, the collision case again
  await post({ type: 'neo:ask', text: 'again' })
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Close Ask Neo' })) })
  expect(document.querySelectorAll('iframe')).toHaveLength(1)
  expect(frame()).toBe(first)
})
