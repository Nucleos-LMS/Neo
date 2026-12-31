/* The first "Image unavailable" fix
 * held in tests but not on live prod: the note was never visible for
 * hv_phone.png on one task. Cause: Markdown rebuilt react-markdown's
 * `components` map on every render, so every re-render REMOUNTED every image.
 * A remount reset the failed state, and a lazy <img> remounted off-screen
 * never retried. Each case below pins one path that renders a task
 * attachment image, plus the two remount guards. */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../lib/tabs', () => ({ useTabs: () => ({ setActiveTitle: () => {} }) }))

import { Markdown } from './Markdown'
import { MessageAttachments } from './MessageBubble'
import { Lightbox } from './Lightbox'
import { AttachmentImage, _resetImageFailures, _setImageProbe, type ProbeResult } from './AttachmentImage'
import { FileViewPage } from '../pages/FileViewPage'

const MISSING = '/api/tasks/4338/attachments/hv_phone.png'

/** The server's answer for each file: only hv_phone / gone files are 404. */
const probe = vi.fn(async (src: string): Promise<ProbeResult> => (/hv_phone|chart\.png/.test(src) ? 'missing' : 'ok'))
beforeEach(() => { _resetImageFailures(); probe.mockClear(); _setImageProbe(probe) })
afterEach(() => vi.restoreAllMocks())

/** Make every <img> look like one whose load ALREADY failed before React
 *  attached onError: complete, no pixels, decode() rejects. */
function stubAlreadyBroken(decodeOk = false) {
  const proto = HTMLImageElement.prototype
  vi.spyOn(proto, 'complete', 'get').mockReturnValue(true)
  vi.spyOn(proto, 'naturalWidth', 'get').mockReturnValue(0)
  Object.defineProperty(proto, 'decode', {
    configurable: true, writable: true,
    value: () => (decodeOk ? Promise.resolve() : Promise.reject(new Error('EncodingError'))),
  })
  return () => { delete (proto as { decode?: unknown }).decode }
}

function md(text: string) {
  return <MemoryRouter><Markdown text={text} /></MemoryRouter>
}

describe('Markdown image: the root cause (remount on re-render)', () => {
  it('a re-render keeps the SAME <img> node (no remount)', () => {
    const text = `![Phone](${MISSING})`
    const { rerender } = render(md(text))
    const before = screen.getByAltText('Phone')
    rerender(md(text))
    rerender(md(text))
    expect(screen.getByAltText('Phone')).toBe(before)
  })

  it('the note survives re-renders of the message', async () => {
    const text = `before\n\n![Phone](${MISSING})`
    const { rerender } = render(md(text))
    fireEvent.error(screen.getByAltText('Phone'))
    expect((await screen.findByTestId('md-image-missing')).textContent).toBe('Image unavailable: hv_phone.png')
    rerender(md(text))
    rerender(md(text + '\n\nmore text streamed in'))
    expect(screen.getByTestId('md-image-missing').textContent).toBe('Image unavailable: hv_phone.png')
    expect(screen.queryByAltText('Phone')).toBeNull()
  })

  it('a fully remounted message (new key) starts as the note, not a blank lazy <img>', async () => {
    const { rerender } = render(<MemoryRouter><Markdown key="a" text={`![Phone](${MISSING})`} /></MemoryRouter>)
    fireEvent.error(screen.getByAltText('Phone'))
    await screen.findByTestId('md-image-missing')
    rerender(<MemoryRouter><Markdown key="b" text={`![Phone](${MISSING})`} /></MemoryRouter>)
    expect(screen.getByTestId('md-image-missing').textContent).toBe('Image unavailable: hv_phone.png')
  })

  it('a signed and an unsigned link to the same missing file share the failure', async () => {
    render(md(`![Phone](${MISSING}?sig=abc)`))
    fireEvent.error(screen.getByAltText('Phone'))
    await screen.findByTestId('md-image-missing')
    render(md(`![Again](${MISSING})`))
    expect(screen.getAllByTestId('md-image-missing')).toHaveLength(2)
  })

  it('ordered lists still keep their literal numbers (component map moved to module scope)', () => {
    const { container } = render(md('1. one\n2. two\n5. five'))
    expect(Array.from(container.querySelectorAll('li')).map(li => li.getAttribute('value'))).toEqual(['1', '2', '5'])
  })
})

describe('an image whose load failed BEFORE onError was attached', () => {
  it('Markdown: detected on mount via complete && naturalWidth === 0', async () => {
    const undo = stubAlreadyBroken()
    try {
      render(md(`![Phone](${MISSING})`))
      await waitFor(() => expect(screen.getByTestId('md-image-missing').textContent).toBe('Image unavailable: hv_phone.png'))
    } finally { undo() }
  })

  it('is NOT flagged when decode() succeeds (an SVG with no intrinsic width)', async () => {
    const undo = stubAlreadyBroken(true)
    try {
      render(md('![Logo](/api/tasks/4338/attachments/logo.svg)'))
      await act(async () => { await Promise.resolve() })
      expect(screen.queryByTestId('md-image-missing')).toBeNull()
      expect(screen.getByAltText('Logo')).toBeTruthy()
    } finally { undo() }
  })

  it('a lazy image that has not started loading (complete=false) is left alone', async () => {
    render(md(`![Phone](${MISSING})`))
    await act(async () => { await Promise.resolve() })
    expect(screen.getByAltText('Phone')).toBeTruthy()
    expect(screen.queryByTestId('md-image-missing')).toBeNull()
  })

  it('AttachmentImage: same mount-time detection', async () => {
    const undo = stubAlreadyBroken()
    try {
      render(<AttachmentImage src={MISSING} alt="x" />)
      await waitFor(() => expect(screen.getByTestId('image-unavailable').textContent).toBe('Image unavailable: hv_phone.png'))
    } finally { undo() }
  })
})

describe('every surface that shows a task attachment image', () => {
  it('message attachment thumbnail', async () => {
    render(<MessageAttachments attachments={[{ name: 'hv_phone.png', url: MISSING } as never]} />)
    fireEvent.error(screen.getByAltText('hv_phone.png'))
    const note = await screen.findByTestId('image-unavailable')
    expect(note.textContent).toBe('Image unavailable: hv_phone.png')
    expect(note.closest('[data-testid="attachment-thumb"]')).not.toBeNull()
  })

  it('full-screen viewer (Lightbox)', async () => {
    render(<Lightbox src={MISSING} alt="Phone" downloadUrl={`${MISSING}?sig=s`} onClose={() => {}} />)
    fireEvent.error(screen.getByAltText('Phone'))
    expect((await screen.findByTestId('lightbox-image-unavailable')).textContent).toBe('Image unavailable: hv_phone.png')
  })

  it('a viewer opened on a file that already failed in the thread shows the note at once', async () => {
    render(md(`![Phone](${MISSING})`))
    fireEvent.error(screen.getByAltText('Phone'))
    await screen.findByTestId('md-image-missing')
    render(<Lightbox src={MISSING} alt="Phone" onClose={() => {}} />)
    expect(screen.getByTestId('lightbox-image-unavailable')).toBeTruthy()
  })

  it('file view page (/view?src=...)', async () => {
    render(
      <MemoryRouter initialEntries={[`/view?src=${encodeURIComponent(MISSING)}`]}>
        <Routes><Route path="/view" element={<FileViewPage />} /></Routes>
      </MemoryRouter>,
    )
    fireEvent.error(screen.getByAltText('hv_phone.png'))
    expect((await screen.findByTestId('file-view-image-unavailable')).textContent).toBe('Image unavailable: hv_phone.png')
  })

  it('AttachmentImage (worker files, browser-run frames): note replaces the picture, onError still fires', async () => {
    const onError = vi.fn()
    render(<AttachmentImage src="/api/tasks/7/attachments/chart.png" alt="chart.png" onError={onError} compact />)
    fireEvent.error(screen.getByAltText('chart.png'))
    expect(onError).toHaveBeenCalledTimes(1)
    expect((await screen.findByTestId('image-unavailable')).textContent).toBe('Image unavailable: chart.png')
    expect(screen.queryByAltText('chart.png')).toBeNull()
  })

  it('an image that loads is untouched', () => {
    render(<AttachmentImage src="/api/tasks/7/attachments/ok.png" alt="ok" />)
    fireEvent.load(screen.getByAltText('ok'))
    expect(screen.getByAltText('ok')).toBeTruthy()
    expect(screen.queryByTestId('image-unavailable')).toBeNull()
  })
})

/* Second follow-up: "Image unavailable: lead_phone_top.png" was
 * reported over a file that exists. On prod the link actually pointed at another
 * task (a 404), but the guard must still never trust a bare error: only a
 * confirmed 404/410 is "missing". */
describe('the note only stands over a CONFIRMED missing file', () => {
  const EXISTS = '/api/tasks/4338/attachments/lead_phone_top.png'

  it('a transient error on a file that exists retries once and is not shown or remembered', async () => {
    render(md(`![Lead](${EXISTS})`))
    const img = screen.getByAltText('Lead') as HTMLImageElement
    const setSrc = vi.spyOn(img, 'setAttribute')
    fireEvent.error(img)
    await waitFor(() => expect(setSrc).toHaveBeenCalledWith('src', EXISTS))
    fireEvent.load(img)
    expect(screen.queryByTestId('md-image-missing')).toBeNull()
    expect(screen.getByAltText('Lead')).toBe(img)
    // A later mount of the same file is a plain image, not the note.
    render(md(`![Again](${EXISTS})`))
    expect(screen.getByAltText('Again')).toBeTruthy()
    expect(screen.queryAllByTestId('md-image-missing')).toHaveLength(0)
  })

  it('two errors on a file the probe cannot confirm show the note for that mount only', async () => {
    probe.mockImplementation(async () => 'unknown' as const) // e.g. a 401 / 503
    const { unmount } = render(md(`![Lead](${EXISTS})`))
    fireEvent.error(screen.getByAltText('Lead'))
    await waitFor(() => expect(probe).toHaveBeenCalledTimes(1))
    await act(async () => { await Promise.resolve() })
    expect(screen.queryByTestId('md-image-missing')).toBeNull() // retried, not failed
    fireEvent.error(screen.getByAltText('Lead'))
    await screen.findByTestId('md-image-missing')
    unmount()
    probe.mockImplementation(async () => 'ok' as const)
    render(md(`![Lead](${EXISTS})`))
    expect(screen.getByAltText('Lead')).toBeTruthy() // not remembered
  })

  it('a lazy-deferred image that an engine reports as complete with no pixels is left alone', async () => {
    const undo = stubAlreadyBroken() // complete=true, naturalWidth=0, decode() rejects
    try {
      render(md(`![Lead](${EXISTS})`))
      await waitFor(() => expect(probe).toHaveBeenCalledWith(EXISTS))
      await act(async () => { await Promise.resolve() })
      expect(screen.queryByTestId('md-image-missing')).toBeNull()
      expect(screen.getByAltText('Lead')).toBeTruthy()
    } finally { undo() }
  })

  it('the probe is a real HEAD: 404/410 missing, 200 ok, anything else unknown', async () => {
    _resetImageFailures() // the real probe
    const answers: Record<string, number> = { a: 404, b: 410, c: 200, d: 401, e: 503 }
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (u: unknown, init?: RequestInit) => {
      expect(init?.method).toBe('HEAD')
      const k = String(u).split('/').pop()!.split('.')[0]
      return new Response(null, { status: answers[k] })
    })
    const seen: string[] = []
    for (const k of Object.keys(answers)) {
      render(md(`![${k}](/api/tasks/9/attachments/${k}.png)`))
      fireEvent.error(screen.getByAltText(k))
    }
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(5))
    await act(async () => { await Promise.resolve() })
    for (const n of screen.queryAllByTestId('md-image-missing')) seen.push(n.textContent ?? '')
    expect(seen.sort()).toEqual(['Image unavailable: a.png', 'Image unavailable: b.png'])
  })

  it('a link into ANOTHER task names that task in the note', async () => {
    window.history.pushState({}, '', '/app/tasks/4338')
    try {
      const OTHER = '/api/tasks/4248/attachments/lead_phone_top.png'
      probe.mockImplementation(async (s: string) => (s.includes('/4248/') || s.includes('hv_phone') ? 'missing' as const : 'ok' as const))
      render(md(`![Lead](${OTHER})`))
      fireEvent.error(screen.getByAltText('Lead'))
      expect((await screen.findByTestId('md-image-missing')).textContent)
        .toBe('Image unavailable: lead_phone_top.png (task 4248)')
      render(md(`![Phone](${MISSING})`))
      fireEvent.error(screen.getByAltText('Phone'))
      await waitFor(() => expect(screen.getAllByTestId('md-image-missing').map(n => n.textContent))
        .toContain('Image unavailable: hv_phone.png'))
    } finally { window.history.pushState({}, '', '/') }
  })
})
