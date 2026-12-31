import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AiCompaniesSettings, AiPermissionPage } from './AiPermission'

const co = (service: string, name: string, agreed = false, isNew = true) =>
  ({ service, name, sends: `What ${name} gets.`, agreed, new: isNew })
const fresh = { companies: [co('a', 'Acme Brains'), co('b', 'Bell Ears')], answered: false, answered_at: null, ask: true }
let now: object
let posts: Record<string, unknown>[]
let fail = 0

beforeEach(() => {
  posts = []; now = fresh; fail = 0
  vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
    if (fail) return new Response('{"error":"x"}', { status: fail })
    if (init?.method === 'POST') {
      const b = JSON.parse(String(init.body)); posts.push(b)
      now = { ...fresh, answered: true, ask: false,
        companies: fresh.companies.map(c => ({ ...c, new: false, agreed: b.agreed.includes(c.service) })) }
    }
    return new Response(JSON.stringify(now), { status: 200 })
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })
const press = (name: string) => fireEvent.click(screen.getByRole('button', { name }))

describe('asking before anything is sent to an AI company', () => {
  it('names the companies the server listed, and links the policy', async () => {
    render(<AiPermissionPage />)
    await screen.findByText('Acme Brains')
    expect(screen.getByText('What Bell Ears gets.')).toBeTruthy()
    expect(screen.getByRole('link', { name: /privacy policy/ }).getAttribute('href')).toBe('/privacy')
    expect(posts).toEqual([])
  })
  it('Agree sends exactly what was shown, then goes away', async () => {
    render(<AiPermissionPage />)
    await screen.findByRole('dialog')
    press('Agree and continue')
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(posts).toEqual([{ shown: ['a', 'b'], agreed: ['a', 'b'] }])
  })
  it('Not now is a no to all of them, and the app opens', async () => {
    render(<AiPermissionPage />)
    await screen.findByRole('dialog')
    press('Not now')
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(posts).toEqual([{ shown: ['a', 'b'], agreed: [] }])
  })
  it('a later addition asks only about the new one', async () => {
    now = { ...fresh, answered: true, companies: [co('a', 'Acme Brains', true, false), co('b', 'Bell Ears')] }
    render(<AiPermissionPage />)
    await screen.findByText('Bell Ears')
    expect(screen.queryByText('Acme Brains')).toBeNull()
    press('Agree and continue')
    await waitFor(() => expect(posts).toEqual([{ shown: ['b'], agreed: ['b'] }]))
  })
  it('stays up and says so when the answer was not saved', async () => {
    render(<AiPermissionPage />)
    await screen.findByRole('dialog')
    fail = 500
    press('Agree and continue')
    expect((await screen.findByRole('alert')).textContent).toMatch(/nothing is shared/)
    expect(screen.getByRole('dialog')).toBeTruthy()
  })
  it('does not block the app when it cannot load', async () => {
    fail = 500
    render(<AiPermissionPage />)
    await waitFor(() => expect(fetch).toHaveBeenCalled())
    expect(screen.queryByRole('dialog')).toBeNull()
  })
})

describe('Settings', () => {
  it('turns one company on and off again', async () => {
    render(<AiCompaniesSettings />)
    const sw = await screen.findByRole('switch', { name: 'Share with Acme Brains' })
    expect(sw.getAttribute('aria-checked')).toBe('false')
    fireEvent.click(sw)
    await waitFor(() => expect(sw.getAttribute('aria-checked')).toBe('true'))
    fireEvent.click(sw)
    await waitFor(() => expect(sw.getAttribute('aria-checked')).toBe('false'))
    expect(posts).toEqual([{ shown: ['a'], agreed: ['a'] }, { shown: ['a'], agreed: [] }])
  })
})
