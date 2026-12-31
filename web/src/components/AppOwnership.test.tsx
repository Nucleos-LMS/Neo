import { act, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { OrgApp } from '../lib/api'
import { AppOwnership } from './AppOwnership'

// A refused delete names a command to copy. It used to vanish after six
// seconds, together with every other note.

const REFUSED =
  'The app was not deleted. Neo could not stop the service of ‘notes’. ' +
  'Ask the server’s administrator to run this, then try again: ' +
  'sudo systemctl disable --now neo-app-notes.service neo-app-notes-egress.service'

let deleteAnswer: Response
const onChanged = vi.fn()

beforeEach(() => {
  vi.useFakeTimers()
  onChanged.mockClear()
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'DELETE') return deleteAnswer
    if (String(url).includes('groups')) return new Response(JSON.stringify({ groups: [] }))
    return new Response(JSON.stringify({ ok: true }))
  }))
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

const show = () => render(
  <MemoryRouter>
    <AppOwnership
      app={{ slug: 'notes', display_name: 'Notes', _owner: 'sam@example.com' } as unknown as OrgApp}
      me="sam@example.com" role="member" onChanged={onChanged} />
  </MemoryRouter>)

const wait = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })

const remove = async () => {
  for (let i = 0; i < 2; i++) {
    fireEvent.click(screen.getAllByRole('button', { name: /delete/i })[0])
    await wait(0)
  }
}

it('keeps a refused delete on screen, command and all', async () => {
  deleteAnswer = new Response(JSON.stringify({ error: REFUSED, code: 'service_still_running' }),
    { status: 409 })
  show()
  await wait(0)
  await remove()
  expect(screen.getByText(REFUSED)).toBeTruthy()
  await wait(10 * 60_000)
  expect(screen.getByText(REFUSED)).toBeTruthy()
  expect(onChanged).not.toHaveBeenCalled()
})

it('still lets a “done” note fade', async () => {
  deleteAnswer = new Response(JSON.stringify({ ok: true, removed: true }))
  const { container } = show()
  await wait(0)
  await remove()
  expect(onChanged).toHaveBeenCalled()
  expect(container.querySelector('.text-green')).toBeTruthy()
  await wait(7000)
  expect(container.querySelector('.text-green')).toBeNull()
})
