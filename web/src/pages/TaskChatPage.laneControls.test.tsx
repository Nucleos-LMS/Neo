// Split view: the thread header carries BOTH the sidebar toggle and close-chat
// (Avery: "now the collapse is there but we lost close chat, should
// have both really").
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { TaskChatPage } from './TaskChatPage'
import { TabsProvider } from '../lib/tabs'

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } })))
})

function mount(lane?: { open: boolean; toggle: () => void }) {
  return render(
    <MemoryRouter initialEntries={['/tasks/3894']}><TabsProvider>
      <Routes><Route path="/tasks/:taskNumber" element={<TaskChatPage lane={lane} />} /></Routes>
    </TabsProvider></MemoryRouter>,
  )
}

describe('thread header lane controls', () => {
  it('split view shows the sidebar toggle AND close chat', () => {
    mount({ open: true, toggle: () => {} })
    expect(screen.getByLabelText('Hide task list')).toBeTruthy()
    const close = screen.getByLabelText('Close chat')
    expect(close.getAttribute('href')).toBe('/tasks')
  })

  it('single view keeps the back caret only', () => {
    mount()
    expect(screen.queryByLabelText('Hide task list')).toBeNull()
    expect(screen.queryByLabelText('Close chat')).toBeNull()
    expect(screen.getByLabelText('Back to tasks')).toBeTruthy()
  })
})
