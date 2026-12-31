import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'

vi.mock('../lib/api', () => ({
  getMe: vi.fn(async () => ({ email: 'owner@example.com' })),
  getSettings: vi.fn(async () => ({ settings: { onboarding_tour: '' } })),
  updateSettings: vi.fn(async () => ({ ok: true })),
  createTask: vi.fn(async () => ({ task_number: 7 })),
  postMessage: vi.fn(async () => ({})),
}))

import * as api from '../lib/api'
import { OnboardingTour } from './OnboardingTour'

const KEY = 'echo:onboarding-tour:v1'
let where = ''
function Where() {
  where = useLocation().pathname
  return null
}

const mount = (at: string) =>
  render(
    <MemoryRouter initialEntries={[at]}>
      <OnboardingTour />
      <Routes>
        <Route path="*" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  )

beforeEach(() => {
  localStorage.clear()
  vi.clearAllMocks()
})
afterEach(() => {
  vi.useRealTimers()
})

it('a deep link on a fresh device is never redirected to Home', async () => {
  mount('/tasks/123')
  // Give the auto-start every chance to fire.
  await act(async () => {
    await new Promise(r => setTimeout(r, 50))
  })
  expect(where).toBe('/tasks/123')
  expect(screen.queryByText('Skip')).toBeNull()
})

it('the tour starts on Home for a fresh device', async () => {
  mount('/')
  expect(await screen.findByText(/skip/i)).toBeTruthy()
  expect(where).toBe('/')
})

it('walking the tour with Next never creates a task or posts', async () => {
  mount('/')
  await screen.findByText(/skip/i)
  let sawFirstTask = false
  for (let i = 0; i < 12; i++) {
    if (screen.queryByText('Your first task')) sawFirstTask = true
    const next = screen.queryByRole('button', { name: /^next/i })
    if (!next) break
    await act(async () => {
      fireEvent.click(next)
      await new Promise(r => setTimeout(r, 20))
    })
  }
  expect(sawFirstTask).toBe(true)
  expect(api.createTask).not.toHaveBeenCalled()
  expect(api.postMessage).not.toHaveBeenCalled()
})

it('a sample task is created only when the person taps for one', async () => {
  mount('/')
  await screen.findByText(/skip/i)
  for (let i = 0; i < 12 && !screen.queryByText('Your first task'); i++) {
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^next/i }))
      await new Promise(r => setTimeout(r, 20))
    })
  }
  expect(api.createTask).not.toHaveBeenCalled()
  fireEvent.click(await screen.findByTestId('tour-start-sample'))
  await waitFor(() => expect(where).toBe('/tasks/7'))
  expect(api.createTask).toHaveBeenCalledTimes(1)
  expect(api.postMessage).toHaveBeenCalledTimes(1)
  expect(screen.getByText('Your first task')).toBeTruthy()
})

it('Skip leaves the person where they are', async () => {
  mount('/')
  const skip = await screen.findByText(/skip/i)
  fireEvent.click(skip)
  await waitFor(() => expect(screen.queryByText(/skip/i)).toBeNull())
  expect(where).toBe('/')
  expect(api.updateSettings).toHaveBeenCalledWith({ onboarding_tour: 'skipped' })
  await waitFor(() => expect(localStorage.getItem(KEY)).toBe('user:owner@example.com'))
})

const settle = () => act(async () => { await new Promise(r => setTimeout(r, 50)) })
const serverSays = (v: string) =>
  vi.mocked(api.getSettings).mockResolvedValueOnce({ settings: { onboarding_tour: v } } as never)

it('skipped on another device: a fresh browser does not show it again', async () => {
  serverSays('skipped')
  mount('/')
  await settle()
  expect(screen.queryByText('Skip')).toBeNull()
})

it('someone else skipping on this browser does not hide it from a new person', async () => {
  localStorage.setItem(KEY, 'user:someone@example.com')
  mount('/')
  expect(await screen.findByText(/skip/i)).toBeTruthy()
})

it('an older per-browser Skip is carried over to the account', async () => {
  localStorage.setItem(KEY, 'skipped')
  mount('/')
  await settle()
  expect(screen.queryByText('Skip')).toBeNull()
  expect(api.updateSettings).toHaveBeenCalledWith({ onboarding_tour: 'skipped' })
})

it('shows nothing when the server cannot say whether it was seen', async () => {
  vi.mocked(api.getSettings).mockRejectedValueOnce(new Error('offline'))
  mount('/')
  await settle()
  expect(screen.queryByText('Skip')).toBeNull()
})

it('the spot marked "Click here to start a task" presses the real button', async () => {
  const pressed = vi.fn()
  Element.prototype.scrollIntoView = vi.fn() // jsdom has none
  render(
    <MemoryRouter initialEntries={['/']}>
      <OnboardingTour />
      <button aria-label="New conversation" onClick={pressed} />
    </MemoryRouter>,
  )
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue(new DOMRect(300, 10, 60, 30))
  await screen.findByText(/skip/i)
  fireEvent.click(screen.getByRole('button', { name: /^next/i }))
  fireEvent.click(screen.getByRole('button', { name: /^next/i }))
  await screen.findByText('Click here to start a task')
  // The ring lies over the real button, so it is what a finger or mouse hits.
  const ring = screen.getByRole('dialog').querySelector('svg > rect[stroke]')!
  expect(ring.getAttribute('pointer-events')).toBe('all')
  fireEvent.click(ring)
  expect(pressed).toHaveBeenCalledTimes(1)
  vi.restoreAllMocks()
})
