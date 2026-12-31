import { afterEach, describe, expect, it } from 'vitest'
import { releaseFocusWithin } from './releaseFocus'

describe('releaseFocusWithin (task 4341 follow-up)', () => {
  afterEach(() => { document.body.innerHTML = '' })

  it('blurs a focused field inside the root, firing blur while still connected', () => {
    document.body.innerHTML = '<aside><input data-pane-kb /></aside><input id="outside" />'
    const input = document.querySelector('[data-pane-kb]') as HTMLInputElement
    let blurred = false
    input.addEventListener('blur', () => { blurred = input.isConnected })
    input.focus()
    releaseFocusWithin(document.querySelector('aside'))
    expect(blurred).toBe(true)
    expect(document.activeElement).toBe(document.body)
  })

  it('leaves focus OUTSIDE the root alone (the composer the person moved to)', () => {
    document.body.innerHTML = '<aside><input /></aside><input id="outside" />'
    const out = document.getElementById('outside') as HTMLInputElement
    out.focus()
    releaseFocusWithin(document.querySelector('aside'))
    expect(document.activeElement).toBe(out)
  })
})
