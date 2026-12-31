import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

// Several iPhone photos in one send must ALL go out, and one
// that cannot be read must hold Send with its name shown, never vanish.
vi.mock('./MicButton', () => ({ MicButton: () => null }))
vi.mock('../lib/api', () => ({
  getParticipants: vi.fn(async () => []),
  addParticipant: vi.fn(),
  getMe: vi.fn(async () => ({ email: 'owner@example.com' })),
  searchContacts: vi.fn(async () => []),
}))

import { Composer } from './Composer'
import { describeDroppedUploads, mergePicked, snapshotPickedFile } from '../lib/pickedFiles'

const jpeg = (tag: number, lastModified: number) =>
  new File([new Uint8Array([0xff, 0xd8, tag, tag, 0xff, 0xd9])], 'image.jpg', {
    type: 'image/jpeg',
    lastModified,
  })

function pick(container: HTMLElement, files: File[]) {
  const input = container.querySelector('input[type="file"]') as HTMLInputElement
  fireEvent.change(input, { target: { files } })
}

describe('Composer: multi-photo attach from a phone', () => {
  it('four photos that share name and size all stage and all send', async () => {
    const onSend = vi.fn()
    const { container } = render(<Composer onSend={onSend} />)
    const four = [1, 2, 3, 4].map(i => jpeg(i, 1000 + i))
    await act(async () => pick(container, four))
    await waitFor(() => expect(screen.getAllByTestId('composer-file-tile')).toHaveLength(4))
    await waitFor(() => expect(screen.getByTestId('composer-send')).not.toBeDisabled())
    await act(async () => fireEvent.click(screen.getByTestId('composer-send')))
    expect(onSend).toHaveBeenCalledTimes(1)
    const sent: File[] = onSend.mock.calls[0][1]
    expect(sent).toHaveLength(4)
    // Snapshotted into memory: same bytes, new File objects.
    for (let i = 0; i < 4; i++) {
      expect(sent[i]).not.toBe(four[i])
      expect(Array.from(new Uint8Array(await sent[i].arrayBuffer()))[2]).toBe(i + 1)
    }
  })

  it('re-picking the very same photo does not stack a copy', async () => {
    const { container } = render(<Composer onSend={vi.fn()} />)
    const a = jpeg(1, 5)
    await act(async () => pick(container, [a]))
    await act(async () => pick(container, [a]))
    await waitFor(() => expect(screen.getAllByTestId('composer-file-tile')).toHaveLength(1))
  })

  it('an empty (purged) photo is flagged and holds Send until removed', async () => {
    const onSend = vi.fn()
    const { container } = render(<Composer onSend={onSend} />)
    const empty = new File([], 'image.jpg', { type: 'image/jpeg', lastModified: 9 })
    await act(async () => pick(container, [jpeg(1, 1), empty, jpeg(2, 2)]))
    await waitFor(() =>
      expect(screen.getByTestId('composer-file-status').textContent).toContain(
        "1 file couldn't be read",
      ),
    )
    expect(screen.getByTestId('composer-send')).toBeDisabled()
    await act(async () => fireEvent.click(screen.getByTestId('composer-send')))
    expect(onSend).not.toHaveBeenCalled()
    await act(async () => fireEvent.click(screen.getAllByLabelText('Remove image.jpg')[1]))
    await waitFor(() => expect(screen.getByTestId('composer-send')).not.toBeDisabled())
    await act(async () => fireEvent.click(screen.getByTestId('composer-send')))
    expect(onSend.mock.calls[0][1]).toHaveLength(2)
  })

  it('picking a failed photo again clears its red tile and unblocks Send', async () => {
    const onSend = vi.fn()
    const { container } = render(<Composer onSend={onSend} />)
    const empty = new File([], 'image.jpg', { type: 'image/jpeg', lastModified: 9 })
    await act(async () => pick(container, [jpeg(1, 1), empty]))
    await waitFor(() => expect(screen.getByTestId('composer-send')).toBeDisabled())
    await waitFor(() => expect(screen.getByTestId('composer-file-status')).toBeTruthy())
    // The re-pick has real bytes and (as on iOS) a new lastModified.
    await act(async () => pick(container, [jpeg(7, 77)]))
    await waitFor(() => expect(screen.getByTestId('composer-send')).not.toBeDisabled())
    expect(screen.getAllByTestId('composer-file-tile')).toHaveLength(2)
    await act(async () => fireEvent.click(screen.getByTestId('composer-send')))
    expect(onSend.mock.calls[0][1]).toHaveLength(2)
  })
})

describe('pickedFiles helpers', () => {
  it('a file whose read throws is reported, not dropped', async () => {
    const f = jpeg(1, 1)
    Object.defineProperty(f, 'arrayBuffer', { value: () => Promise.reject(new Error('gone')) })
    const p = await snapshotPickedFile(f)
    expect(p.file).toBe(f)
    expect(p.error).toMatch(/could not be read/)
  })

  it('large files are kept as picked, not copied', async () => {
    const f = jpeg(1, 1)
    expect((await snapshotPickedFile(f, 2)).file).toBe(f)
  })

  it('a later pick of an already-staged photo is skipped even with a new lastModified', () => {
    const a = jpeg(1, 1)
    const again = jpeg(1, 999)
    expect(mergePicked([a], [{ file: again }], () => false).files).toEqual([a])
  })

  it('photos picked together are all kept even when name and size match', () => {
    const picked = [jpeg(1, 1), jpeg(2, 2), jpeg(3, 3)].map(file => ({ file }))
    expect(mergePicked([], picked, () => false).files).toHaveLength(3)
  })

  it('names the files the server did not store', () => {
    expect(describeDroppedUploads(4, { attachments_saved: 4 })).toBeNull()
    expect(describeDroppedUploads(4, {})).toBeNull()
    expect(
      describeDroppedUploads(4, {
        attachments_saved: 2,
        attachments_skipped: [
          { name: 'image.jpg', reason: 'empty (0 bytes)' },
          { name: 'board.jpg', reason: 'empty (0 bytes)' },
        ],
      }),
    ).toBe(
      '2 of 4 attached files did not arrive: image.jpg (empty (0 bytes)), board.jpg (empty (0 bytes)). Attach them again and resend.',
    )
  })
})
