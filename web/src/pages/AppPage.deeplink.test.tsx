/* Deep links into an app: the host URL's #fragment is handed to the
 * app's frame, so /apps/<slug>#/finding/<id> opens that finding, not the app's home. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, render } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import * as api from '../lib/api'

vi.mock('../components/TaskPanel', () => ({ TASK_PANEL_CLEARANCE: 'with-panel', TaskPanel: () => null }))
import { AppPage, MAX_APP_HASH, withAppHash } from './AppPage'

const URL_ = 'https://acme.apps.example.com/t/TOK/'
beforeEach(() => {
  localStorage.clear()
  vi.spyOn(api, 'mintAppUrl').mockResolvedValue({ url: URL_ } as never)
  vi.spyOn(api, 'listOrgApps').mockResolvedValue([{ slug: 'acme', display_name: 'Acme', kind: 'app' }] as never)
})
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

const open = async (entry: string) => {
  await act(async () => {
    render(
      <MemoryRouter initialEntries={[entry]}>
        <Routes><Route path="/apps/:slug" element={<AppPage />} /></Routes>
      </MemoryRouter>,
    )
  })
  return document.querySelector('iframe') as HTMLIFrameElement
}

it('forwards the host fragment into the app frame', async () => {
  const f = await open('/apps/acme#/finding/A-devtools-users-acme')
  expect(f.getAttribute('src')).toBe(URL_ + '#/finding/A-devtools-users-acme')
})

it('leaves the frame URL alone when there is no fragment', async () => {
  const f = await open('/apps/acme')
  expect(f.getAttribute('src')).toBe(URL_)
})

it('keeps the minted origin, path and token; replaces only the fragment', () => {
  expect(withAppHash(URL_ + '#old', '#/issues')).toBe(URL_ + '#/issues')
  expect(new URL(withAppHash(URL_, '#//evil.example.com/x')).origin).toBe('https://acme.apps.example.com')
  expect(withAppHash(URL_, '#' + 'x'.repeat(MAX_APP_HASH))).toBe(URL_)
  expect(withAppHash(URL_, '#')).toBe(URL_)
  expect(withAppHash('not a url', '#/x')).toBe('not a url')
})
