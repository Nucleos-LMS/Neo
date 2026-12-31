import type { ReactElement } from 'react'
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { describe, expect, it } from 'vitest'

import { attachmentDownloadHref, attachmentFileName, servedFileHref } from '../lib/attachmentUrl'
import { TabsProvider } from '../lib/tabs'
import { Lightbox } from './Lightbox'
import LinkLongPress from './LinkLongPress'
import { Markdown } from './Markdown'
import { MessageAttachments } from './MessageBubble'

/* Avery: an attached image opened in a preview with NO
 * way to download it, and right-click offered no download either. */

const SIGNED = '/api/tasks/4281/attachments/IMG_6922.jpeg?sig=abc.123'

describe('attachmentDownloadHref', () => {
  it('adds download=1 and KEEPS the sig', () => {
    expect(attachmentDownloadHref(SIGNED)).toBe('/api/tasks/4281/attachments/IMG_6922.jpeg?sig=abc.123&download=1')
  })
  it('works on a bare and an absolute URL', () => {
    expect(attachmentDownloadHref('/api/tasks/7/attachments/a%20b.pdf')).toBe('/api/tasks/7/attachments/a%20b.pdf?download=1')
    expect(attachmentDownloadHref('https://neo.example.org/api/tasks/7/attachments/x.png')).toBe(
      'https://neo.example.org/api/tasks/7/attachments/x.png?download=1')
  })
  it('is null for anything that is not a task attachment', () => {
    expect(attachmentDownloadHref('https://example.com/x.png')).toBeNull()
    expect(attachmentDownloadHref('/api/tasks/7/files')).toBeNull()
    expect(attachmentDownloadHref(undefined)).toBeNull()
  })
  it('names the file, decoded', () => {
    expect(attachmentFileName('/api/tasks/7/attachments/a%20b.pdf?sig=1')).toBe('a b.pdf')
  })
})

describe('servedFileHref', () => {
  const meta = { _files: { 'a b.png': 'm1' } }
  it('carries the mark of the file, so a swapped picture is fetched again', () => {
    expect(servedFileHref('/api/tasks/7/attachments/a%20b.png', meta)).toBe('/api/tasks/7/attachments/a%20b.png?v=m1')
    expect(servedFileHref(SIGNED, meta)).toBe(`${SIGNED}&v=m1`)
  })
  it('leaves everything else alone', () => {
    expect(servedFileHref('https://example.com/x.png', meta)).toBe('https://example.com/x.png')
    expect(servedFileHref(SIGNED, {})).toBe(SIGNED)
    expect(servedFileHref(SIGNED, undefined)).toBe(SIGNED)
  })
})

describe('Lightbox Download', () => {
  it('shows a Download link to the ?download=1 url of the ORIGINAL (signed) file', () => {
    render(
      <Lightbox
        src="/api/tasks/4281/attachments/IMG_6922.jpeg"
        downloadUrl={SIGNED}
        onClose={() => {}}
      />,
    )
    const a = screen.getByRole('link', { name: 'Download IMG_6922.jpeg' })
    expect(a.getAttribute('href')).toBe('/api/tasks/4281/attachments/IMG_6922.jpeg?sig=abc.123&download=1')
    expect(a.getAttribute('download')).toBe('IMG_6922.jpeg')
    expect(a.textContent).toContain('Download')
  })
  it('clicking Download does not close the viewer', () => {
    let closed = false
    render(<Lightbox src={SIGNED} onClose={() => { closed = true }} />)
    fireEvent.click(screen.getByTestId('lightbox-download'))
    expect(closed).toBe(false)
  })
  it('a cross-origin image gets no (useless) download link', () => {
    render(<Lightbox src="https://elsewhere.example.com/pic.png" onClose={() => {}} />)
    expect(screen.queryByTestId('lightbox-download')).toBeNull()
  })
})

function inRouter(el: ReactElement) {
  return render(
    <MemoryRouter initialEntries={['/tasks/4281']}>
      <TabsProvider>
        <LinkLongPress />
        <Routes><Route path="*" element={el} /></Routes>
      </TabsProvider>
    </MemoryRouter>,
  )
}

describe('message images and links', () => {
  it('an attachment image is a real <img> inside an <a href> to the file, plus a Download button', () => {
    const { container } = inRouter(<Markdown text={`![x](${SIGNED})`} />)
    const img = container.querySelector('img')!
    expect(img.closest('a')?.getAttribute('href')).toBe(SIGNED)
    fireEvent.load(img)
    const dl = screen.getByTestId('attachment-download')
    expect(dl.getAttribute('href')).toBe('/api/tasks/4281/attachments/IMG_6922.jpeg?sig=abc.123&download=1')
    expect(dl.getAttribute('download')).toBe('IMG_6922.jpeg')
  })
  it('plain click on the image still opens the viewer, which has Download', () => {
    const { container } = inRouter(<Markdown text={`![x](${SIGNED})`} />)
    const img = container.querySelector('img')!
    fireEvent.load(img)
    fireEvent.click(img)
    expect(screen.getByRole('dialog')).toBeTruthy()
    expect(screen.getByTestId('lightbox-download').getAttribute('href')).toContain('sig=abc.123&download=1')
  })
  it('an external image stays a plain image (no link, no download)', () => {
    const { container } = inRouter(<Markdown text="![x](https://example.com/pic.png)" />)
    expect(container.querySelector('img')!.closest('a')).toBeNull()
    expect(screen.queryByTestId('attachment-download')).toBeNull()
  })
  it('an image already inside a link does not nest a second anchor', () => {
    const { container } = inRouter(<Markdown text={`[![x](${SIGNED})](${SIGNED})`} />)
    expect(container.querySelectorAll('a a').length).toBe(0)
    // The enclosing link carries the one download icon.
    expect(screen.getAllByTestId('attachment-download')).toHaveLength(1)
  })
  it('a link to an attachment gets a trailing download icon', () => {
    inRouter(<Markdown text={`see [the photo](${SIGNED})`} />)
    const dl = screen.getByRole('link', { name: 'Download IMG_6922.jpeg' })
    expect(dl.getAttribute('href')).toContain('download=1')
  })
  it('right-click on an attachment link: the Neo menu offers Download', () => {
    inRouter(<Markdown text={`see [the photo](${SIGNED})`} />)
    fireEvent.contextMenu(screen.getByText('the photo'), { clientX: 10, clientY: 10 })
    const item = screen.getByTestId('link-menu-download')
    expect(item.getAttribute('href')).toContain('/api/tasks/4281/attachments/IMG_6922.jpeg?sig=abc.123&download=1')
    expect(item.getAttribute('download')).toBe('IMG_6922.jpeg')
  })
  it('right-click on an attachment IMAGE: the Neo menu offers Download', () => {
    const { container } = inRouter(<Markdown text={`![x](${SIGNED})`} />)
    fireEvent.contextMenu(container.querySelector('img')!, { clientX: 10, clientY: 10 })
    expect(screen.getByTestId('link-menu-download')).toBeTruthy()
  })
  it('right-click on an external link: no Download item', () => {
    inRouter(<Markdown text="[ext](https://example.com/a)" />)
    fireEvent.contextMenu(screen.getByText('ext'), { clientX: 10, clientY: 10 })
    expect(screen.getByTestId('link-menu')).toBeTruthy()
    expect(screen.queryByTestId('link-menu-download')).toBeNull()
  })
})

describe('MessageAttachments', () => {
  it('an image thumbnail gets a Download button', () => {
    inRouter(<MessageAttachments attachments={[{ name: 'IMG_6922.jpeg', url: SIGNED }]} />)
    const dl = screen.getByTestId('attachment-download')
    expect(dl.getAttribute('href')).toBe('/api/tasks/4281/attachments/IMG_6922.jpeg?sig=abc.123&download=1')
  })
  // A tap opened the file in a new tab, which the iOS app hands to
  // Safari (another cookie jar, another account) -> raw JSON 404. A tap must
  // open the in-app viewer instead; the href stays for long-press/modifiers.
  it('a tap on an image thumbnail opens the in-app viewer, not a new tab', () => {
    inRouter(<MessageAttachments attachments={[{ name: 'IMG_6667.jpeg', url: SIGNED }]} />)
    const thumb = screen.getByTestId('attachment-thumb')
    expect(thumb.getAttribute('href')).toBe(SIGNED)
    expect(document.querySelector('[role="dialog"]')).toBeNull()
    // fireEvent returns false when the handler called preventDefault().
    expect(fireEvent.click(thumb, { button: 0 })).toBe(false)
    expect(document.querySelector('[role="dialog"]')).toBeTruthy()
  })
  it('a modifier click keeps the browser default (new tab)', () => {
    inRouter(<MessageAttachments attachments={[{ name: 'IMG_6667.jpeg', url: SIGNED }]} />)
    expect(fireEvent.click(screen.getByTestId('attachment-thumb'), { button: 0, metaKey: true })).toBe(true)
    expect(document.querySelector('[role="dialog"]')).toBeNull()
  })
})
