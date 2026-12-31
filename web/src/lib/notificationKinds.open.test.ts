import { expect, it, vi } from 'vitest'
import { openNotificationUrl } from './notificationKinds'

const opened = (url: string) => {
  const navigate = vi.fn()
  const load = vi.fn()
  openNotificationUrl(url, navigate, load)
  return { navigate: navigate.mock.calls, load: load.mock.calls }
}

it('loads the page where a held send is answered, which is not part of the app', () => {
  const href = `${window.location.origin}/approve/send/abc?x=1`
  expect(opened(href)).toEqual({ navigate: [], load: [['/approve/send/abc?x=1']] })
  expect(opened('/approve/send/abc')).toEqual({ navigate: [], load: [['/approve/send/abc']] })
})

it('keeps every other link inside the app', () => {
  expect(opened(`${window.location.origin}/app/tasks/12`)).toEqual({ navigate: [['/tasks/12']], load: [] })
})

it('stays on this site whatever host the link names', () => {
  expect(opened('https://alias.example/approve/send/abc').load).toEqual([['/approve/send/abc']])
})
