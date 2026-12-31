import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import * as api from '../../lib/api'
import { VaultPane } from './VaultPane'

/* /settings/vault/:entryId opens that entry; the URL follows the open row;
 * the entry can be pinned to Apps. */

let saved: string[] = []
let where = ''
function Where() { where = useLocation().pathname; return null }

beforeEach(() => {
  saved = []
  Element.prototype.scrollIntoView = vi.fn()
  vi.spyOn(api, 'listVault').mockResolvedValue({
    provisioned: true,
    entries: [
      { id: '7', label: 'Sample login', kind: 'login', username: 'n@x', has_totp: false },
      { id: '8', label: 'Bank', kind: 'login', username: 'b@x' },
    ],
  } as never)
  vi.spyOn(api, 'getSettings').mockImplementation(async () => ({ settings: { pinned_apps: saved } }) as never)
  vi.spyOn(api, 'updateSettings').mockImplementation(async patch => {
    saved = (patch as { pinned_apps: string[] }).pinned_apps
    return { ok: true, settings: { pinned_apps: saved } } as never
  })
})
afterEach(() => vi.restoreAllMocks())

const at = (path: string) => render(
  <MemoryRouter initialEntries={[path]}>
    <Where />
    <Routes>
      <Route path="/settings/vault" element={<VaultPane />} />
      <Route path="/settings/vault/:entryId" element={<VaultPane />} />
    </Routes>
  </MemoryRouter>,
)

it('a deep link opens that entry', async () => {
  at('/settings/vault/7')
  await waitFor(() => expect(screen.getByText('Copy link')).toBeTruthy())
  // Open row repeats the username in its details; the closed one doesn't.
  expect(screen.getAllByText('n@x')).toHaveLength(2)
  expect(screen.getAllByText('b@x')).toHaveLength(1)
  // Every row carries its vault number, the name Neo uses in chat.
  expect(screen.getByText('#7')).toBeTruthy()
  expect(screen.getByText('#8')).toBeTruthy()
})

it('a link to an entry that is not yours says so', async () => {
  at('/settings/vault/99')
  await waitFor(() => expect(screen.getByText(/isn't in your vault/)).toBeTruthy())
})

it('opening and closing a row moves the URL', async () => {
  at('/settings/vault')
  await waitFor(() => expect(screen.getByText('Bank')).toBeTruthy())
  fireEvent.click(screen.getByText('Bank'))
  await waitFor(() => expect(where).toBe('/settings/vault/8'))
  // The open row also shows the (editable) Name field: tap the row header.
  fireEvent.click(screen.getAllByText('Bank')[0])
  await waitFor(() => expect(where).toBe('/settings/vault'))
})

it('Pin to Apps saves a vault pin', async () => {
  at('/settings/vault/7')
  await waitFor(() => expect(screen.getByText('Pin to Apps')).toBeTruthy())
  fireEvent.click(screen.getByText('Pin to Apps'))
  await waitFor(() => expect(saved).toEqual(['vault:7']))
  expect(screen.getByText('Unpin from Apps')).toBeTruthy()
})
