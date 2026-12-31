import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { ReactionTrigger } from './ReactionPicker'
import { buildCatalog, loadEmojiCatalog, unifiedToNative } from '../lib/emojiCatalog'

vi.mock('../lib/api', () => ({
  fetchRecentEmojis: () => Promise.resolve({ emojis: [] }),
}))

describe('emoji catalog', () => {
  it('converts unified codes to native emoji', () => {
    expect(unifiedToNative('1f600')).toBe('😀')
    expect(unifiedToNative('2764-fe0f')).toBe('❤️')
  })

  it('loads every category and drops emoji too new to render', async () => {
    const cats = await loadEmojiCatalog()
    expect(cats.map(c => c.key)).toEqual([
      'smileys_people', 'animals_nature', 'food_drink', 'travel_places',
      'activities', 'objects', 'symbols', 'flags',
    ])
    const total = cats.reduce((n, c) => n + c.emojis.length, 0)
    expect(total).toBeGreaterThan(1500)
    const built = buildCatalog({
      categories: { objects: { name: 'objects' } },
      emojis: { objects: [{ n: ['old'], u: '1f4a1', a: '0.6' }, { n: ['new'], u: '1fae9', a: '16' }] },
    })
    expect(built).toEqual([{ key: 'objects', name: 'Objects', emojis: [{ emoji: '💡', name: 'old' }] }])
  })
})

describe('reaction picker browse grid', () => {
  it('shows the full catalog without typing, paged, and picks from it', async () => {
    const onPick = vi.fn()
    render(<ReactionTrigger onPick={onPick} />)
    fireEvent.click(screen.getByLabelText('Add reaction'))
    expect(screen.queryByText('Type to search emoji')).toBeNull()
    const grid = await screen.findByTestId('emoji-browse')
    // first page only — not all ~1,850 buttons at once
    const buttons = grid.querySelectorAll('button')
    expect(buttons.length).toBeGreaterThan(100)
    expect(buttons.length).toBeLessThanOrEqual(200)
    fireEvent.click(screen.getByTitle('grinning face'))
    expect(onPick).toHaveBeenCalledWith('😀')
  })

  it('jump tab renders a later category on demand', async () => {
    render(<ReactionTrigger onPick={() => {}} />)
    fireEvent.click(screen.getByLabelText('Add reaction'))
    await screen.findByTestId('emoji-browse')
    expect(screen.queryByRole('region', { name: 'Flags' })).toBeNull()
    fireEvent.click(screen.getByRole('tab', { name: 'Flags' }))
    expect(await screen.findByRole('region', { name: 'Flags' })).toBeTruthy()
  })
})
