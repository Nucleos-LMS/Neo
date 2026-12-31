import { expect, it, vi, afterEach } from 'vitest'
import { render, screen, cleanup, fireEvent } from '@testing-library/react'

import { RichBodyEditor } from './RichBodyEditor'

// The email card's rich body is edited in place. The editor is
// uncontrolled while the person is in it (re-setting innerHTML mid-typing
// throws the caret to the start) and nothing unsanitized reaches the DOM.

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it('does not overwrite the DOM while the person is typing in it', () => {
  const { rerender } = render(<RichBodyEditor id="b" html="<p>one</p>" onHtml={() => {}} />)
  const el = screen.getByTestId('email-rich-body')
  el.focus()
  el.innerHTML = '<p>one and a half</p>' // typed, not yet echoed back
  rerender(<RichBodyEditor id="b" html="<p>server copy</p>" onHtml={() => {}} />)
  expect(el.innerHTML).toBe('<p>one and a half</p>')
  // Not focused: an external change is shown.
  el.blur()
  rerender(<RichBodyEditor id="b" html="<p>two</p>" onHtml={() => {}} />)
  expect(el.innerHTML).toBe('<p>two</p>')
})

it('pastes only sanitized HTML and emits sanitized edits', () => {
  const inserted: string[] = []
  const exec = vi.fn((_cmd: string, _ui: boolean, val?: string) => { inserted.push(String(val)); return true })
  Object.defineProperty(document, 'execCommand', { value: exec, configurable: true })
  const onHtml = vi.fn()
  render(<RichBodyEditor id="b" html="<p>x</p>" onHtml={onHtml} />)
  const el = screen.getByTestId('email-rich-body')
  fireEvent.paste(el, {
    clipboardData: {
      getData: (t: string) => (t === 'text/html' ? '<b>hi</b><img src=x onerror="alert(1)"><script>alert(2)</script>' : ''),
    },
  })
  expect(inserted).toEqual(['<b>hi</b>'])
  el.innerHTML = '<p onclick="x()">y</p>'
  fireEvent.input(el)
  expect(onHtml).toHaveBeenLastCalledWith('<p>y</p>', undefined)
})
