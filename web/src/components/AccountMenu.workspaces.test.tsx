import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

import { AccountMenu } from './AccountMenu'
import { STORAGE_KEY, addWorkspace } from '../lib/workspaces'

const ME = {
  email: 'alex@example.com',
  name: 'Alex Example',
  provider: 'google',
  role: 'member',
  accounts: [{ email: 'alex@example.com', name: 'Alex Example', provider: 'google' }],
  org: { assistant_name: 'Neo', product_name: 'Neo', assistant_mailbox: '', internal_domains: [], org_name: 'Example Org' },
}

beforeEach(() => {
  localStorage.clear()
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    const body = url.includes('/me') ? ME : {}
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }))
})

function openMenu() {
  render(<MemoryRouter><AccountMenu /></MemoryRouter>)
  fireEvent.click(screen.getByRole('button', { name: 'Account menu' }))
}

describe('AccountMenu workspace switcher', () => {
  it('lists this workspace by org name, marked current', async () => {
    openMenu()
    expect(await screen.findByText('Example Org')).toBeTruthy()
    const here = document.querySelector(`[data-workspace="${window.location.origin}"]`)
    expect(here?.querySelector('[aria-current="true"]')).toBeTruthy()
    const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]')
    expect(saved[0]).toMatchObject({ origin: window.location.origin, label: 'Example Org', email: 'alex@example.com' })
  })

  it('links another workspace to its own app root (its own sign-in)', async () => {
    addWorkspace('neo.other.example', 'Other Co')
    openMenu()
    const link = (await screen.findByText('Other Co')).closest('a')
    expect(link?.getAttribute('href')).toBe('https://neo.other.example/app/')
  })

  it('adds a workspace by address and rejects a bad one', async () => {
    openMenu()
    fireEvent.click(await screen.findByRole('button', { name: /Add a workspace/ }))
    const input = screen.getByLabelText('Workspace address')
    fireEvent.change(input, { target: { value: 'javascript:alert(1)' } })
    fireEvent.submit(input.closest('form')!)
    expect(screen.getByRole('alert').textContent).toMatch(/Neo address/)
    fireEvent.change(input, { target: { value: 'neo.acme.example' } })
    fireEvent.submit(input.closest('form')!)
    await waitFor(() => expect(screen.getByText('neo.acme.example')).toBeTruthy())
    expect(screen.getByText('neo.acme.example').closest('a')?.getAttribute('href')).toBe('https://neo.acme.example/app/')
  })

  it('removes a workspace from the list', async () => {
    addWorkspace('neo.other.example', 'Other Co')
    openMenu()
    await screen.findByText('Other Co')
    fireEvent.click(screen.getByRole('button', { name: 'Remove neo.other.example from this list' }))
    await waitFor(() => expect(screen.queryByText('Other Co')).toBeNull())
  })
})
