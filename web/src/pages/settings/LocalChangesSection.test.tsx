/* "Suggest this to Neo": nothing private is offered for sharing, nothing is
 * shared on the first tap, and the task goes out under the person's account. */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const api = vi.hoisted(() => ({
  getNeoLocalChanges: vi.fn(), getNeoSuggestion: vi.fn(), createTask: vi.fn(), postMessage: vi.fn(),
}))
vi.mock('../../lib/api', async (orig) => ({ ...(await orig<typeof import('../../lib/api')>()), ...api }))

import { LocalChangesSection } from './LocalChangesSection'

const SHA = 'a'.repeat(40)
const clean = {
  sha: SHA, title: 'Bigger buttons', files: ['web/src/a.tsx'], patch: '+big', findings: [],
  upstream_repo: 'example/neo',
}
const show = (repo = 'example/neo') => render(
  <MemoryRouter><LocalChangesSection repo={repo} busy={false} onSaveRepo={vi.fn()} /></MemoryRouter>)

describe('Suggest this to Neo', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.getNeoLocalChanges.mockResolvedValue({ mods: [{ sha: SHA, name: 'Bigger buttons' }], upstream_repo: '' })
    api.createTask.mockResolvedValue({ task_number: 7 })
    api.postMessage.mockResolvedValue({})
  })

  it('shows the exact patch first and only the second tap starts the pull request', async () => {
    api.getNeoSuggestion.mockResolvedValue(clean)
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Suggest this to Neo' }))
    expect((await screen.findByLabelText('What would be shared')).textContent).toContain('+big')
    expect(api.createTask).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Open pull request' }))
    await waitFor(() => expect(api.postMessage).toHaveBeenCalled())
    const prompt = api.postMessage.mock.calls[0][1] as string
    expect(prompt).toContain('https://github.com/example/neo')
    expect(prompt).toContain('MY own GitHub account')
    expect(prompt).toContain(SHA)
  })

  it('offers no way to share a change that holds something private', async () => {
    api.getNeoSuggestion.mockResolvedValue({
      ...clean, findings: [{ file: 'web/src/a.tsx', line: 3, what: 'org_mailbox', text: 'a@example.org' }],
    })
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Suggest this to Neo' }))
    expect(await screen.findByText(/would become public/)).toBeTruthy()
    expect(screen.getByText(/a@example.org/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Open pull request' })).toBeNull()
  })

  it('says why a change cannot be suggested on its own', async () => {
    api.getNeoSuggestion.mockRejectedValue(new Error('builds on another change'))
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Suggest this to Neo' }))
    expect(await screen.findByText(/builds on another change/)).toBeTruthy()
  })

  it('shows a repository name that was saved after the page opened', async () => {
    const box = (repo: string) => (
      <MemoryRouter><LocalChangesSection repo={repo} busy={false} onSaveRepo={vi.fn()} /></MemoryRouter>)
    const { rerender } = render(box('old/name'))
    const input = await screen.findByPlaceholderText<HTMLInputElement>('owner/name')
    fireEvent.change(input, { target: { value: 'half-typed' } })
    rerender(box('old/name'))
    expect(input.value).toBe('half-typed')
    rerender(box('new/name'))
    expect(input.value).toBe('new/name')
  })

  it('is off until the repository is set', async () => {
    show('')
    const b = await screen.findByRole('button', { name: 'Suggest this to Neo' }) as HTMLButtonElement
    expect(b.disabled).toBe(true)
  })
})
