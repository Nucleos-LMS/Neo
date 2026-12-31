import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it } from 'vitest'

import { Markdown } from './Markdown'
import { _resetImageFailures, _setImageProbe } from './AttachmentImage'

beforeEach(() => { _resetImageFailures(); _setImageProbe(async () => 'missing') })

/* A reply linked hv_phone.png, a file that was
 * never saved. The <img> 404'd and the thread showed the browser's broken
 * glyph in a bordered chip, which read as "every image is broken". A failed
 * image must say, in words, which file is unavailable. */
describe('an inline image that fails to load', () => {
  it('is replaced by a visible "Image unavailable: <name>" note', async () => {
    render(
      <MemoryRouter>
        <Markdown text={'![Phone](/api/tasks/4338/attachments/hv_phone.png)'} />
      </MemoryRouter>,
    )
    const img = screen.getByAltText('Phone')
    expect(screen.queryByTestId('md-image-missing')).toBeNull()
    fireEvent.error(img)
    const note = await screen.findByTestId('md-image-missing')
    expect(note.textContent).toBe('Image unavailable: hv_phone.png')
    expect(screen.queryByAltText('Phone')).toBeNull()
  })

  it('still renders an image that loads', () => {
    render(
      <MemoryRouter>
        <Markdown text={'![Top](/api/tasks/4338/attachments/nl2_top.png)'} />
      </MemoryRouter>,
    )
    fireEvent.load(screen.getByAltText('Top'))
    expect(screen.getByAltText('Top')).toBeTruthy()
    expect(screen.queryByTestId('md-image-missing')).toBeNull()
  })
})
