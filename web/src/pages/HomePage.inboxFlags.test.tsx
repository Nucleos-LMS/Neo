/* The Inbox flags card: what triage of the viewer's own mail thought worth a
 * look. It must tell "could not load" apart from "nothing flagged". */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import * as api from '../lib/api'
import { TriageSection } from './HomePage'
import { clearPaintCache } from '../lib/paintCache'

const item = (id: number, priority: string) =>
  ({ id, priority, title: `Mail ${id}`, summary: '', source: 'email', source_ref: '' }) as never

async function draw() {
  await act(async () => { render(<MemoryRouter><TriageSection /></MemoryRouter>) })
}

beforeEach(() => { localStorage.clear(); clearPaintCache() })
afterEach(() => { vi.restoreAllMocks(); clearPaintCache(); localStorage.clear() })

it('lists what needs a look, and leaves low priority mail out', async () => {
  vi.spyOn(api, 'getTriage').mockResolvedValue({ items: [item(1, 'high'), item(2, 'low'), item(3, 'medium')] } as never)
  await draw()
  expect(screen.getByText('Mail 1')).toBeTruthy()
  expect(screen.getByText('Mail 3')).toBeTruthy()
  expect(screen.queryByText('Mail 2')).toBeNull()
})

it('says so when nothing is flagged', async () => {
  vi.spyOn(api, 'getTriage').mockResolvedValue({ items: [] } as never)
  await draw()
  expect(screen.getByText('Nothing flagged in your inbox.')).toBeTruthy()
})

it('a failed load is not shown as an empty inbox', async () => {
  vi.spyOn(api, 'getTriage').mockRejectedValue(new Error('down'))
  await draw()
  expect(screen.getByText(/Couldn't load your inbox flags/)).toBeTruthy()
  expect(screen.queryByText('Nothing flagged in your inbox.')).toBeNull()
})
