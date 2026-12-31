import { describe, it, expect, beforeEach, vi } from 'vitest'

vi.mock('../lib/api', async (orig) => ({
  ...(await orig<typeof import('../lib/api')>()),
  updateSettings: vi.fn(async (b: { collapse_reminders: boolean }) => ({ ok: true, settings: { collapse_reminders: b.collapse_reminders } })),
}))
import { updateSettings } from '../lib/api'
import { render, screen, fireEvent, act, waitFor } from '@testing-library/react'
import { ReminderMessage, reminderPreview, isLongReminder } from './MessageBubble'
import { cacheCollapseReminders } from '../lib/collapseReminders'

const LONG = 'Check-in on detached job **ffeval**. Run `detach.py status ffeval` and post ONE line of status.\nIf it finished, report.'

function renderChip(text: string) {
  return render(
    <ReminderMessage time="7:00 PM" speakText={text}>
      <div data-testid="full">{text}</div>
    </ReminderMessage>,
  )
}

describe('ReminderMessage collapse (icon-only)', () => {
  beforeEach(() => localStorage.clear())

  it('collapses a reminder to an icon with NO text by default, expands on tap', () => {
    renderChip(LONG)
    expect(screen.queryByTestId('full')).toBeNull()
    const btn = screen.getByTestId('reminder-collapsed')
    expect(btn.textContent).toBe('')
    expect(screen.queryByText(/Check-in/)).toBeNull()
    expect(btn.getAttribute('aria-label')).toContain('7:00 PM')
    fireEvent.click(btn)
    expect(screen.getByTestId('full')).toBeTruthy()
    fireEvent.click(screen.getByText('Show less'))
    expect(screen.queryByTestId('full')).toBeNull()
    expect(screen.getByTestId('reminder-collapsed')).toBeTruthy()
  })

  it('short reminders collapse to the icon too', () => {
    renderChip('Call Acme')
    expect(screen.queryByTestId('full')).toBeNull()
    expect(screen.queryByText('Call Acme')).toBeNull()
    fireEvent.click(screen.getByTestId('reminder-collapsed'))
    expect(screen.getByTestId('full')).toBeTruthy()
  })

  it('setting off: reminders render in full, and a live flip collapses them', () => {
    cacheCollapseReminders(false)
    renderChip(LONG)
    expect(screen.getByTestId('full')).toBeTruthy()
    act(() => cacheCollapseReminders(true))
    expect(screen.queryByTestId('full')).toBeNull()
    expect(screen.getByTestId('reminder-collapsed')).toBeTruthy()
  })

  it('older server without the key keeps the default (on)', () => {
    cacheCollapseReminders(undefined)
    renderChip(LONG)
    expect(screen.getByTestId('reminder-collapsed')).toBeTruthy()
  })

  it('preview strips markdown; length rule', () => {
    expect(reminderPreview('**Hi** [link](http://x) `code`\n- item')).toBe('Hi link code item')
    expect(isLongReminder('short')).toBe(false)
    expect(isLongReminder('a\nb')).toBe(true)
    expect(isLongReminder('x'.repeat(81))).toBe(true)
  })

  it('⋯ menu on the open chip: collapse this one, and flip the default (PATCHes the setting)', async () => {
    renderChip(LONG)
    fireEvent.click(screen.getByTestId('reminder-collapsed'))
    fireEvent.click(screen.getByLabelText('Reminder options'))
    fireEvent.click(screen.getByText('Collapse this reminder'))
    expect(screen.queryByTestId('full')).toBeNull()
    fireEvent.click(screen.getByTestId('reminder-collapsed'))
    fireEvent.click(screen.getByLabelText('Reminder options'))
    fireEvent.click(screen.getByRole('menuitemcheckbox'))
    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith({ collapse_reminders: false }))
    await waitFor(() => expect(screen.getByTestId('full')).toBeTruthy())
    expect(localStorage.getItem('echo.collapseReminders.v1')).toBe('0')
  })

  it('default off: the menu can still collapse one reminder by hand', () => {
    cacheCollapseReminders(false)
    renderChip(LONG)
    fireEvent.click(screen.getByLabelText('Reminder options'))
    fireEvent.click(screen.getByText('Collapse this reminder'))
    expect(screen.getByTestId('reminder-collapsed')).toBeTruthy()
  })
})

describe('ReminderGroup + menu', () => {
  beforeEach(() => localStorage.clear())

  it('back-to-back reminders show ONE icon with a count, open to all, fold back', async () => {
    const { ReminderGroup } = await import('./MessageBubble')
    render(
      <ReminderGroup count={3} firstTime="7:00 PM" lastTime="7:40 PM">
        {['a', 'b', 'c'].map(k => (
          <ReminderMessage key={k} time="7:00 PM" speakText={k}>
            <div data-testid={`full-${k}`}>{k}</div>
          </ReminderMessage>
        ))}
      </ReminderGroup>,
    )
    expect(screen.getAllByTestId('reminder-group-collapsed')).toHaveLength(1)
    expect(screen.queryByTestId('reminder-collapsed')).toBeNull()
    expect(screen.getByTestId('reminder-group-collapsed').textContent).toBe('3')
    fireEvent.click(screen.getByTestId('reminder-group-collapsed'))
    for (const k of ['a', 'b', 'c']) expect(screen.getByTestId(`full-${k}`)).toBeTruthy()
    fireEvent.click(screen.getByText(/Show less \(3 reminders\)/))
    expect(screen.queryByTestId('full-a')).toBeNull()
    expect(screen.getByTestId('reminder-group-collapsed')).toBeTruthy()
  })

  it('the options menu is portalled to <body> (not clipped by the chip)', () => {
    renderChip('Call Acme')
    fireEvent.click(screen.getByTestId('reminder-collapsed'))
    fireEvent.click(screen.getByLabelText('Reminder options'))
    const menu = screen.getByRole('menu')
    expect(menu.parentElement).toBe(document.body)
    expect(menu.className).toContain('fixed')
  })
})
