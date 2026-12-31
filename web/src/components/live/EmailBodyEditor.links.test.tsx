import { expect, it, vi, afterEach } from 'vitest'
import { render, cleanup, fireEvent, act, screen } from '@testing-library/react'

import { EmailBodyEditor, textToHtml } from './EmailBodyEditor'
import { bodyToText } from './EditableEmailDraftCard'

// An Outlook @mention is <a href="mailto:…">@Neo</a>.
// The card showed it as literal "[@Neo](mailto:neo@org7.example)" with no link
// popup, and the next save wrote that literal markdown back into Outlook.

const OUTLOOK =
  '<div>See <a href="https://x.test/doc">the doc</a> and ' +
  '<a href="mailto:neo@org7.example" id="OWAAM1" class="_rp_x"><span>@Neo</span></a>, thanks.</div>'

afterEach(() => cleanup())

// A TAP (Avery is on an iPad). jsdom has no layout, so ProseMirror's mouse
// click pipeline can't resolve a position; the touch path is the real one.
function tap(el: HTMLElement) {
  fireEvent.touchStart(el, { touches: [{ clientX: 5, clientY: 5 }] })
  fireEvent.touchEnd(el, { changedTouches: [{ clientX: 5, clientY: 5 }] })
}

it('Outlook anchors (https + mailto) mirror to markdown links', () => {
  expect(bodyToText(OUTLOOK)).toBe(
    'See [the doc](https://x.test/doc) and [@Neo](mailto:neo@org7.example), thanks.',
  )
})

it('the editor renders both as real anchors, not literal markdown', () => {
  const html = textToHtml(bodyToText(OUTLOOK))
  expect(html).toContain('<a href="https://x.test/doc">the doc</a>')
  expect(html).toContain('<a href="mailto:neo@org7.example">@Neo</a>')
  expect(html).not.toContain('](')
})

it('never links javascript: or an unvalidated mailto', () => {
  expect(textToHtml('[x](javascript:alert(1))')).not.toContain('<a')
  expect(textToHtml('[x](mailto:javascript:alert(1))')).not.toContain('<a')
  expect(textToHtml('[x](mailto:not-an-address)')).not.toContain('<a')
})

it('mounted editor: mailto link is a real <a> and tapping it opens the link popup', async () => {
  const onBody = vi.fn()
  const { container } = render(
    <EmailBodyEditor value={bodyToText(OUTLOOK)} onBody={onBody} />,
  )
  // TipTap mounts asynchronously.
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })
  const a = container.querySelector('a[href="mailto:neo@org7.example"]') as HTMLElement
  expect(a).not.toBeNull()
  expect(a.textContent).toBe('@Neo')
  expect(container.textContent).not.toContain('](mailto')
  expect(container.querySelector('a[href="https://x.test/doc"]')).not.toBeNull()
  tap(a)
  expect(await screen.findByText('Copy link')).toBeTruthy()
  expect(screen.getByText('Edit link')).toBeTruthy()
  expect(screen.getAllByText('mailto:neo@org7.example').length).toBeGreaterThan(0)
})

it('an edit elsewhere keeps both links as markdown links (server renders <a>)', async () => {
  const onBody = vi.fn()
  const { container } = render(<EmailBodyEditor value={bodyToText(OUTLOOK)} onBody={onBody} />)
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })
  const pm = container.querySelector('.ProseMirror') as HTMLElement
  // Blur flushes docToText of the current doc — the exact text a save sends.
  fireEvent.focus(pm)
  fireEvent.blur(pm)
  const sent = onBody.mock.calls.at(-1)?.[0] as string
  expect(sent).toContain('[@Neo](mailto:neo@org7.example)')
  expect(sent).toContain('[the doc](https://x.test/doc)')
})

it('https link in the editor also opens the popup', async () => {
  const { container } = render(<EmailBodyEditor value={bodyToText(OUTLOOK)} onBody={() => {}} />)
  await act(async () => { await new Promise(r => setTimeout(r, 0)) })
  tap(container.querySelector('a[href="https://x.test/doc"]') as HTMLElement)
  expect(await screen.findByText('Edit link')).toBeTruthy()
})
