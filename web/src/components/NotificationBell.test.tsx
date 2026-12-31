import { expect, it, vi, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom'

import { NotificationBell } from './NotificationBell'

// Regression test for Alex: clicking a notification navigated to
// the task, and going back left the dropdown still open.

const ROW = {
  id: 1,
  user_email: 'alex@example.com',
  kind: 'mention',
  title: 'Mentioned you',
  body: 'in task 123',
  url: 'https://neo.example.com/app/tasks/123',
  task_number: 123,
  channels: [],
  created_at: 1762000000,
  read_at: null,
}

// A second unread row: once ROW is tapped it is read and leaves the bell
// (owner: read rows remove themselves from the lists), so the
// back-navigation half of the test needs something still listed.
const ROW2 = {
  ...ROW,
  id: 2,
  title: 'Approval waiting',
  body: 'in task 124',
  url: 'https://neo.example.com/app/tasks/124',
  task_number: 124,
}

function stubFetch() {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/notifications/read')) {
        return new Response(JSON.stringify({ ok: true, marked: 1 }), { status: 200 })
      }
      return new Response(
        JSON.stringify({ notifications: [ROW, ROW2], unread_count: 2 }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      )
    }),
  )
}

afterEach(() => {
  vi.unstubAllGlobals()
})

// NotificationBell is rendered once per page header (TaskListPage,
// SettingsLayout, ...), and a layout like SettingsLayout keeps that single
// header instance mounted across a nested-route change (an <Outlet/>
// swapping underneath it). Model that shape here: the bell is a sibling of
// <Routes>, so it never remounts on navigation — only its own pathname
// effect can close it, same as it would in SettingsLayout.
function TaskPage() {
  const navigate = useNavigate()
  return (
    <>
      <span>Task page</span>
      <button type="button" onClick={() => navigate(-1)}>
        Back
      </button>
    </>
  )
}

function Shell() {
  return (
    <div>
      <NotificationBell />
      <Routes>
        <Route path="/" element={<span>Home</span>} />
        <Route path="/tasks/:taskNumber" element={<TaskPage />} />
      </Routes>
    </div>
  )
}

it('closes the dropdown when navigating to a task, and stays closed on back-navigation', async () => {
  stubFetch()
  render(
    <MemoryRouter initialEntries={['/']}>
      <Shell />
    </MemoryRouter>,
  )

  await waitFor(() => expect(screen.getByLabelText('Notifications')).toBeInTheDocument())
  fireEvent.click(screen.getByLabelText('Notifications'))
  await waitFor(() => expect(screen.getByText('Mentioned you')).toBeInTheDocument())

  // Click the row: navigates to the task AND closes the dropdown itself
  // (openRow()'s own setOpen(false)) — not the behavior under test yet.
  fireEvent.click(screen.getByText('Mentioned you'))
  await waitFor(() => expect(screen.getByText('Task page')).toBeInTheDocument())
  expect(screen.queryByText('Mentioned you')).not.toBeInTheDocument()

  // Re-open the dropdown: the tapped row is read now, so it is gone from
  // the bell; the other unread row is still listed.
  fireEvent.click(screen.getByLabelText('Notifications'))
  await waitFor(() => expect(screen.getByText('Approval waiting')).toBeInTheDocument())
  expect(screen.queryByText('Mentioned you')).not.toBeInTheDocument()

  // Use the browser's own Back button: this never calls openRow(), so only
  // the route-change effect can close a dropdown that's open when the route
  // changes underneath it.
  fireEvent.click(screen.getByText('Back'))

  await waitFor(() => expect(screen.getByText('Home')).toBeInTheDocument())
  expect(screen.queryByText('Approval waiting')).not.toBeInTheDocument()
})
