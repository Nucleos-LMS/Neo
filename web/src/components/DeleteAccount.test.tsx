import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DeleteAccount } from './DeleteAccount'

const plan = {
  email: 'pat@example.net', blocked: null, proof: 'password', confirm_word: 'DELETE',
  handed_to: ['kim@example.net'],
  counts: { threads: 2, threads_handed_over: 1, apps: 1, apps_handed_over: 0, devices: 1,
    reminders: 0, saved_logins: 3, connections: 1 },
}
let posts: Record<string, unknown>[] = []
let answer: [number, unknown] = [200, { ok: true, active: null }]

function serve(p: object) {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      posts.push({ url, ...JSON.parse(String(init.body)) })
      return new Response(JSON.stringify(answer[1]), { status: answer[0] })
    }
    return new Response(JSON.stringify({ ...plan, ...p }), { status: 200 })
  }))
}

const press = (name: string | RegExp) => fireEvent.click(screen.getByRole('button', { name }))
const red = () => screen.getByRole('button', { name: 'Delete my account' }) as HTMLButtonElement
const type = (label: RegExp, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } })

beforeEach(() => { posts = []; answer = [200, { ok: true, active: null }] })
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

describe('Delete my account', () => {
  it('says what goes and what stays, and Cancel sends nothing', async () => {
    serve({})
    render(<DeleteAccount />)
    press(/Delete my account…/)
    await screen.findByText('pat@example.net')
    expect(screen.getByText('2 threads, with their files')).toBeTruthy()
    expect(screen.getByText(/1 shared thread other people use, with the files in it. It goes to kim@example.net/)).toBeTruthy()
    press('Cancel')
    expect(screen.queryByText('pat@example.net')).toBeNull()
    expect(posts).toEqual([])
  })

  it('hands the keyboard on when it opens and back when it closes', async () => {
    serve({})
    render(<DeleteAccount />)
    press(/Delete my account…/)
    const line = await screen.findByText(/You are deleting/)
    await waitFor(() => expect(document.activeElement).toBe(line))
    press('Cancel')
    await waitFor(() => expect(document.activeElement)
      .toBe(screen.getByRole('button', { name: /Delete my account…/ })))
  })

  it('needs the exact word and the password', async () => {
    serve({})
    const done = vi.fn()
    render(<DeleteAccount onDone={done} />)
    press(/Delete my account…/)
    await screen.findByText('pat@example.net')
    expect(red().disabled).toBe(true)
    type(/to confirm/, 'delete'); type(/password/, 'secret')
    expect(red().disabled).toBe(true)
    type(/to confirm/, 'DELETE')
    fireEvent.click(red())
    await waitFor(() => expect(done).toHaveBeenCalled())
    expect(posts).toEqual([{ url: expect.stringMatching(/\/me\/account\/delete$/), confirm: 'DELETE', password: 'secret' }])
  })

  it('a wrong password says so and keeps the form', async () => {
    serve({}); answer = [403, { error: 'password_wrong' }]
    const done = vi.fn()
    render(<DeleteAccount onDone={done} />)
    press(/Delete my account…/)
    await screen.findByText('pat@example.net')
    type(/to confirm/, 'DELETE'); type(/password/, 'nope')
    fireEvent.click(red())
    expect((await screen.findByRole('alert')).textContent).toMatch(/not right/)
    await waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText(/password/)))
    expect(done).not.toHaveBeenCalled()
  })

  it('without a password asks for a new sign-in, or nothing when it is recent', async () => {
    serve({ proof: 'sign_in_again' })
    render(<DeleteAccount />)
    press(/Delete my account…/)
    const link = await screen.findByRole('link', { name: 'Sign in again' })
    expect(link.getAttribute('href')).toMatch(/^\/logout\?next=%2Fapp%2Fsettings/)
    expect(screen.queryByLabelText(/to confirm/)).toBeNull()
    cleanup(); serve({ proof: 'recent' })
    render(<DeleteAccount />)
    press(/Delete my account…/)
    await screen.findByText('pat@example.net')
    expect(screen.queryByLabelText(/password/)).toBeNull()
    type(/to confirm/, 'DELETE')
    expect(red().disabled).toBe(false)
  })

  it('the last owner is told what to do first and gets no form', async () => {
    serve({ blocked: 'last_owner' })
    render(<DeleteAccount />)
    press(/Delete my account…/)
    expect((await screen.findByRole('alert')).textContent).toMatch(/only super admin/)
    expect(screen.queryByLabelText(/to confirm/)).toBeNull()
  })

  const owner = {
    blocked: 'main_owner',
    hand_over: { possible: true, why: null, confirm_word: 'HAND OVER',
      people: [{ email: 'kim@example.net', name: 'Kim' }, { email: 'boss@example.net', name: '' }] },
  }
  const handOver = () => screen.getByRole('button', { name: 'Make them the main owner' }) as HTMLButtonElement

  it('the main owner hands over first, with a person, the word and the password', async () => {
    serve(owner)
    answer = [200, { ok: true, main_owner: 'kim@example.net' }]
    render(<DeleteAccount />)
    press(/Delete my account…/)
    await screen.findByText(/Somebody else has to take that over/)
    type(/to confirm/, 'HAND OVER'); type(/password/, 'secret')
    expect(handOver().disabled).toBe(true)
    type(/New main owner/, 'kim@example.net')
    fireEvent.click(handOver())
    expect((await screen.findByRole('status')).textContent).toMatch(/kim@example.net is the main owner now/)
    expect(posts).toEqual([{ url: expect.stringMatching(/\/me\/account\/hand-over$/),
      to: 'kim@example.net', confirm: 'HAND OVER', password: 'secret' }])
  })

  it('says why a hand-over did not happen', async () => {
    serve(owner)
    answer = [409, { error: 'cannot_hand_over', reason: 'still_running' }]
    render(<DeleteAccount />)
    press(/Delete my account…/)
    await screen.findByText(/Somebody else has to take that over/)
    type(/New main owner/, 'kim@example.net'); type(/to confirm/, 'HAND OVER'); type(/password/, 'x')
    fireEvent.click(handOver())
    expect((await screen.findByRole('alert')).textContent).toMatch(/still working in one of your threads/)
  })

  it.each([['nobody', /make someone else a super admin/], ['server_fixed', /settings file/]])(
    'no form when it cannot be done: %s', async (why, text) => {
      serve({ blocked: 'main_owner', hand_over: { possible: false, why, people: [], confirm_word: 'HAND OVER' } })
      render(<DeleteAccount />)
      press(/Delete my account…/)
      expect((await screen.findByRole('alert')).textContent).toMatch(text)
      expect(screen.queryByLabelText(/to confirm/)).toBeNull()
    })

  it('counts what was disconnected earlier', async () => {
    serve({ counts: { ...plan.counts, disconnected: 2 } })
    render(<DeleteAccount />)
    press(/Delete my account…/)
    expect(await screen.findByText('2 connections you disconnected earlier')).toBeTruthy()
  })
})
