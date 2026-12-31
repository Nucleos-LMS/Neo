import { describe, it, expect, afterEach } from 'vitest'
import { mapParagraph, rangeFor, paintWord, screenWords } from './wordHighlight'
import { tokenizeWords, speakableText } from './wordCursor'

afterEach(() => {
  paintWord('handsfree-word', null)
  document.body.innerHTML = ''
})

function mount(html: string) {
  const row = document.createElement('div')
  row.setAttribute('data-mid', '42')
  row.innerHTML = html
  document.body.appendChild(row)
  return row
}

describe('word highlight (DOM half)', () => {
  it('maps spoken words onto the rendered markdown, across inline elements', () => {
    const md = 'Intro line here that is long enough to stand alone as a paragraph.\n\nThe **card** you needed had [scrolled](http://x) out of reach.'
    const html = '<p>Intro line here that is long enough to stand alone as a paragraph.</p>'
      + '<p>The <strong>card</strong> you needed had <a href="http://x">scrolled</a> out of reach.</p>'
    mount(html)
    const para = md.split('\n\n')[1]
    const spoken = tokenizeWords(speakableText(para))
    const wm = mapParagraph('42', para, spoken.map(w => w.norm))!
    expect(wm).not.toBeNull()
    const idx = spoken.findIndex(w => w.norm === 'scrolled')
    expect(rangeFor(wm, idx)!.toString()).toBe('scrolled')
    expect(rangeFor(wm, spoken.findIndex(w => w.norm === 'card'))!.toString()).toBe('card')
    expect(rangeFor(wm, spoken.length - 1)!.toString()).toBe('reach.')
  })

  it('returns null when the message is not on screen', () => {
    expect(mapParagraph('nope', 'x', ['x'])).toBeNull()
  })

  it('without the Highlight API it draws an overlay and never touches the message DOM', () => {
    const row = mount('<p>Some words to read aloud for the overlay test, long enough.</p>')
    const before = row.innerHTML
    const words = screenWords([row.querySelector('p')!])
    const r = document.createRange()
    r.setStart(words[1].node, words[1].start)
    r.setEnd(words[1].node, words[1].end)
    paintWord('handsfree-word', r)
    expect(document.querySelectorAll('.handsfree-word-overlay').length).toBe(1)
    paintWord('handsfree-word', r)
    expect(document.querySelectorAll('.handsfree-word-overlay').length).toBe(1)
    expect(row.innerHTML).toBe(before)
    paintWord('handsfree-word', null)
    expect(document.querySelectorAll('.handsfree-word-overlay').length).toBe(0)
  })

  it('uses the Highlight API when present', () => {
    const set = new Map<string, unknown>()
    const g = globalThis as unknown as { Highlight?: unknown; CSS: { highlights?: unknown } }
    const prevH = g.Highlight
    const prevReg = g.CSS.highlights
    g.Highlight = class { ranges: Range[]; constructor(...r: Range[]) { this.ranges = r } }
    g.CSS.highlights = { set: (k: string, v: unknown) => set.set(k, v), delete: (k: string) => set.delete(k) }
    try {
      mount('<p>alpha beta</p>')
      const r = document.createRange()
      r.selectNodeContents(document.querySelector('p')!)
      paintWord('handsfree-word', r)
      expect(set.has('handsfree-word')).toBe(true)
      expect(document.querySelectorAll('.handsfree-word-overlay').length).toBe(0)
      paintWord('handsfree-word', null)
      expect(set.has('handsfree-word')).toBe(false)
    } finally {
      g.Highlight = prevH
      g.CSS.highlights = prevReg
    }
  })
})
